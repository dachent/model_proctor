#!/usr/bin/env python3
"""AB-1#9 on the shipped command: the shared state is put back before B starts.

The audit (recut rc-1) found the named test refusing a verdict from failed
restore evidence and never observing A's changed bytes being put back, or B
being kept from starting. Both acts are driven here the way a sprint runs them:
`packages/arguspilot/ab_spec.py --stage before_a` takes the state, A writes in
it, `--stage before_b` puts it back and answers `may_start_b`. A restore that
cannot be made refuses the stage, and the state is left as A left it.

Red when the command's restore step is removed (`--stage before_b` then only
reports that it is done), or when a retry sets the state aside a second time.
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

import ab_acceptance_lib as lib  # noqa: E402

TOOL = _REPO / "packages" / "arguspilot" / "ab_spec.py"

#: The state A finds and the state A leaves: literals of this test's own, so a
#: product constant moving cannot move the answer.
BEFORE = b"the shared ledger, as A found it\n"
AFTER = b"A wrote its own row here\n"
BYTES = b"\x00\x01deep"

_SHOP = []


def setUpModule():
    _SHOP.append(lib.Shop())


def tearDownModule():
    while _SHOP:
        _SHOP.pop().close()


def spec_for(state, snapshot):
    """One honest sprint's spec, its shared state named by this test."""
    line = _SHOP[0].line()
    line.pr(1, {lib.TEXT: '{"label": 2}\n'})
    _SHOP[0].flush()
    evidence = lib.Evidence(line)
    spec_path = Path(evidence.write())
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["shared_state"] = {"path": str(state), "snapshot": str(snapshot)}
    named = spec_path.with_name(spec_path.stem + "-state.json")
    named.write_text(json.dumps(spec), encoding="utf-8")
    return named


def run(stage, spec):
    """The shipped command, as a process: what the sprint runs before A and B."""
    done = subprocess.run(
        [sys.executable, "-B", str(TOOL), "--spec", str(spec), "--stage", stage],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    text = done.stdout or ""
    answer = {}
    start = text.find("{")
    while start != -1:
        try:
            answer = json.loads(text[start:])
            break
        except ValueError:
            start = text.find("{", start + 1)
    return done, answer


def taken(work):
    """A state folder with files A will change, delete and add to."""
    state = work / "shared"
    (state / "deep").mkdir(parents=True)
    (state / "ledger.txt").write_bytes(BEFORE)
    (state / "deep" / "row.bin").write_bytes(BYTES)
    return state


def a_wrote(state):
    (state / "ledger.txt").write_bytes(AFTER)
    (state / "deep" / "row.bin").unlink()
    (state / "extra.bin").write_bytes(b"a run's leftovers")


def kept_beside(state):
    return sorted(one.name for one in state.parent.iterdir()
                  if one.name.startswith("shared.before-b-")
                  and ".before-b-new-" not in one.name)


class Restore(unittest.TestCase):
    """The act the clause names, at the command a sprint runs before B."""

    def work(self, prefix):
        work = Path(tempfile.mkdtemp(prefix=prefix))
        self.addCleanup(__import__("shutil").rmtree, work, ignore_errors=True)
        return work

    def test_the_changed_bytes_are_back_before_b_may_start(self):
        """Red: `before_b` answers done and the state is still A's."""
        work = self.work("ab-proof-restore-")
        state = taken(work)
        snapshot = work / "snapshot"
        spec = spec_for(state, snapshot)
        before_a, answer = run("before_a", spec)
        self.assertEqual(before_a.returncode, 0, before_a.stdout + before_a.stderr)
        self.assertTrue(answer.get("ok"), answer)
        a_wrote(state)
        before_b, answer = run("before_b", spec)
        self.assertEqual(before_b.returncode, 0, before_b.stdout + before_b.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), BEFORE,
                         "A's row is still in the shared state when B starts")
        self.assertEqual((state / "deep" / "row.bin").read_bytes(), BYTES,
                         "the file A deleted was not put back")
        self.assertFalse((state / "extra.bin").exists(),
                         "a file A added is still in the state B starts on")
        # the one record beside the runs says what was put back, with the take
        body = json.loads(spec.read_text(encoding="utf-8"))
        beside = Path(body["runs"]["reference"]["report"]).parent
        ours = []
        for one in sorted(beside.glob("ab-shared-state-*.json.restored")):
            found = json.loads(one.read_text(encoding="utf-8"))
            # the record holds the resolved path; an 8.3 temp folder is the same
            # folder (GitHub's RUNNER~1), so both sides are resolved here
            if os.path.realpath(found.get("path") or "") == \
                    os.path.realpath(str(state)):
                ours.append(found)
        self.assertEqual(len(ours), 1, ours)
        body = ours[0]
        self.assertEqual(body.get("stage"), "done", body)
        self.assertIn("ledger.txt", body.get("files") or {}, body)

    def test_a_restore_that_cannot_be_made_stops_b_and_withdraws_nothing(self):
        """Red: B starts when the snapshot no longer holds what was taken."""
        work = self.work("ab-proof-stops-")
        state = taken(work)
        snapshot = work / "snapshot"
        spec = spec_for(state, snapshot)
        run("before_a", spec)
        a_wrote(state)
        (snapshot / "ledger.txt").write_bytes(b"someone else edited the snapshot\n")
        before_b, answer = run("before_b", spec)
        self.assertNotEqual(before_b.returncode, 0, before_b.stdout)
        self.assertFalse(answer.get("may_start_b"), answer)
        self.assertIn("ab_snapshot_changed", answer.get("codes") or [], answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), AFTER,
                         "the state was withdrawn before the snapshot was checked")

    def test_a_second_stage_sets_nothing_aside_twice(self):
        """Red: a retry renames the state again and the first kept folder is lost."""
        work = self.work("ab-proof-retry-")
        state = taken(work)
        snapshot = work / "snapshot"
        spec = spec_for(state, snapshot)
        run("before_a", spec)
        a_wrote(state)
        first, answer = run("before_b", spec)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        again, answer = run("before_b", spec)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), BEFORE)
        self.assertEqual(len(kept_beside(state)), 1, kept_beside(state))
        kept = Path(state.parent / kept_beside(state)[0])
        self.assertEqual((kept / "ledger.txt").read_bytes(), AFTER,
                         "the folder A's run used is not kept")


if __name__ == "__main__":
    unittest.main()
