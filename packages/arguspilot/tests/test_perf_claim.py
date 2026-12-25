"""The perf-claim reader refuses an unpaired claim through its own code."""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import state_schema  # noqa: E402
import perf_claim  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "perf"
OK = json.loads((FIXTURES / "claim_ok.json").read_text(encoding="utf-8"))
SINGLE = json.loads((FIXTURES / "claim_single.json").read_text(encoding="utf-8"))
EQUAL = json.loads((FIXTURES / "claim_equal.json").read_text(encoding="utf-8"))
PAIR = dict(OK["measurement"]["results"])
TIMING = FIXTURES / "time_pair.py"
SCRIPT_SHA = perf_claim.script_digest(TIMING)
WORK_SCRIPT = "packages/arguspilot/tests/fixtures/perf/time_pair.py"


def head_commit():
    """The commit this tree is at."""
    return subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def head_digest():
    """The digest of the script as that commit holds it."""
    blob = subprocess.run(["git", "-C", str(REPO_ROOT), "show",
                           "HEAD:" + WORK_SCRIPT], capture_output=True).stdout
    return hashlib.sha256(blob.replace(b"\r\n", b"\n")).hexdigest()


COMMIT = head_commit()
SCRIPT_SHA = head_digest()


def changed(**parts):
    """The standing claim with one part of its measurement replaced."""
    document = live(json.loads(json.dumps(OK)))
    document["measurement"].update(parts)
    return document


def live(document):
    """The claim pointed at the script and the commit this tree holds now.

    A recorded claim names the commit its script was registered in; in the tree
    under test the script and the commit move with every commit, so the tests bind
    the document to the head they run on instead of a frozen pair.
    """
    document["measurement"]["script_sha256"] = SCRIPT_SHA
    document["measurement"]["script_commit"] = COMMIT
    return document


def store_with(folder, measurement_id, results, attempt=2, discriminating=1,
               refused=None, script_sha=None, origin="runner"):
    """A control.db holding one measurement, written through the shipped schema."""
    Path(folder).mkdir(parents=True, exist_ok=True)
    database = Path(folder) / "control.db"
    conn = state_schema.open_control(database, create=True,
                                     at="2026-12-24T09:00:00Z")
    try:
        conn.execute(
            "INSERT INTO definitional_rulings (id, question, owner_verbatim, "
            "condition_state, created_at) VALUES ('D-2', 'which arm is faster', "
            "'your own words', 'OPEN', '2026-12-24T09:00:00Z')")
        conn.execute(
            "INSERT INTO events (id, seq, at, kind, entity_type, entity_id, "
            "revision_after, payload) VALUES (?, ?, '2026-12-24T09:04:00Z', "
            "'measurement', 'measurement', ?, 0, ?)",
            ("measurement:%s:create:1" % measurement_id,
             abs(hash(measurement_id)) % 100000, measurement_id,
             json.dumps({"origin": origin, "script_sha256": script_sha or SCRIPT_SHA,
                         "script_path": WORK_SCRIPT})))
        conn.execute(
            "INSERT INTO measurements (id, definitional_id, attempt_no, script_path, "
            "script_sha256, script_commit, run_by, started_at, ended_at, results, "
            "discriminating, refused_reason) VALUES (?, 'D-2', ?, ?, ?, ?, 'runner', "
            "'2026-12-24T09:00:00Z', '2026-12-24T09:04:00Z', ?, ?, ?)",
            (measurement_id, attempt, WORK_SCRIPT, script_sha or SCRIPT_SHA,
             COMMIT, json.dumps(results), discriminating, refused))
        conn.commit()
    finally:
        conn.close()
    return database


class Claim(unittest.TestCase):
    # Red: an unpaired claim is accepted.
    def test_a_claim_without_a_paired_measurement_is_rejected(self):
        equal_work = {"arm-a": {"steps": 2000, "output_sha256": "c" * 64},
                      "arm-b": {"steps": 2000, "output_sha256": "d" * 64}}
        clock_only = {"arm-a": {"seconds": 9}, "arm-b": {"seconds": 2}}
        with tempfile.TemporaryDirectory(prefix="perf-") as folder:
            cases = {
                "no measurement": (dict(OK, measurement=None), None,
                                   "no measurement"),
                "nothing at all": ({key: value for key, value in OK.items()
                                    if key != "measurement"}, None,
                                   "no measurement"),
                "no store": (OK, None, "no store"),
                "one arm": (SINGLE, (SINGLE["measurement"]["measurement_id"],
                                     {"arm-a": PAIR["arm-a"]}), "one candidate"),
                "equal work": (changed(results=equal_work),
                               ("M-6d1f0a2c9b7e4a51", equal_work), "equal work"),
                "one attempt": (OK, ("M-6d1f0a2c9b7e4a51", PAIR, 1), "one attempt"),
                "not discriminating": (OK, ("M-6d1f0a2c9b7e4a51", PAIR, 2, 0),
                                       "discriminating"),
                "refused already": (changed(refused_reason="output_cap"),
                                    ("M-6d1f0a2c9b7e4a51", PAIR, 2, None,
                                     "output_cap"), "refused"),
                "only a clock": (changed(results=clock_only),
                                 ("M-6d1f0a2c9b7e4a51", clock_only),
                                 "no counted work"),
                "a caller's own row": (OK, ("M-6d1f0a2c9b7e4a51", PAIR, 2, 1,
                                            None, None, "caller"), "written by"),
                "other numbers than the store's": (
                    changed(results={"arm-a": {"steps": 7, "output_sha256": "e" * 64},
                                     "arm-b": {"steps": 2, "output_sha256": "f" * 64}}),
                    ("M-6d1f0a2c9b7e4a51", PAIR), "not the store's"),
            }
            for index, (name, (document, seed, said)) in enumerate(cases.items()):
                with self.subTest(name):
                    if isinstance(document, dict) and isinstance(
                            document.get("measurement"), dict):
                        document = live(document)
                    store = None
                    if seed is not None:
                        store = store_with(Path(folder) / str(index), *seed)
                    answer = perf_claim.claim(document, store=store)
                    self.assertFalse(answer.ok, name)
                    self.assertEqual(answer.code, "perf_unpaired", name)
                    self.assertIn(said, answer.detail, name)

    # Red: every claim is refused.
    def test_a_paired_claim_stands(self):
        with tempfile.TemporaryDirectory(prefix="perf-") as folder:
            database = store_with(folder, "M-6d1f0a2c9b7e4a51", PAIR)
            answer = perf_claim.claim(live(OK), store=database)
            self.assertTrue(answer.ok, answer.detail)
            self.assertEqual(answer.measurement_id, "M-6d1f0a2c9b7e4a51")
            claim_file = Path(folder) / "live.json"
            claim_file.write_text(json.dumps(live(OK)), encoding="utf-8")
            self.assertEqual(perf_claim.main(["check", "--claim", str(claim_file),
                                              "--store", str(database),
                                              "--repo", str(REPO_ROOT)]), 0)

    # Red: the claim file is believed as it stands -- its ids and its script's
    # digest are never looked up.
    def test_a_claim_that_the_store_does_not_confirm_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="perf-") as folder:
            database = store_with(folder, "M-6d1f0a2c9b7e4a51", PAIR)
            for name, document, said in (
                    ("unknown id", changed(measurement_id="M-nope"), "unknown"),
                    ("another script", changed(script_sha256="0" * 64),
                     "the store"),
                    ("no commit", changed(script_commit=None), "commit"),
                    ("a short hash", changed(script_sha256="abc"),
                     "names no script sha256"),
                    ("a commit that is not one", changed(script_commit="0" * 40),
                     "not in")):
                with self.subTest(name):
                    answer = perf_claim.claim(document, store=database)
                    self.assertFalse(answer.ok, name)
                    self.assertIn(said, answer.detail, name)
            refused = store_with(Path(folder) / "refused", "M-refused",
                                 {"arm-a": PAIR["arm-a"]},
                                 refused="output_cap", discriminating=None)
            answer = perf_claim.claim(changed(measurement_id="M-refused"),
                                      store=refused)
            self.assertFalse(answer.ok)
            self.assertIn("refused", answer.detail)

    def test_a_wrong_shape_is_one_typed_refusal(self):
        """Red: a wrong shape raises."""
        cases = {
            "not an object": ["arms"],
            "no arms": {key: value for key, value in OK.items() if key != "arms"},
            "one arm named": dict(OK, arms=["arm-a"]),
            "the same arm twice": dict(OK, arms=["arm-a", "arm-a"]),
            "arms as text": dict(OK, arms="arm-a, arm-b"),
            "measurement as text": dict(OK, measurement="M-1"),
            "results as a list": dict(OK, measurement=dict(OK["measurement"],
                                                           results=["work"])),
            "another schema": dict(OK, schema="bvh.perf.claim/2"),
        }
        for name, document in cases.items():
            with self.subTest(name):
                with self.assertRaises(perf_claim.Refused) as caught:
                    perf_claim.claim(document, store="nowhere.db")
                self.assertEqual(caught.exception.code, "claim_invalid", name)


class TimingScript(unittest.TestCase):
    def run_script(self, request):
        return subprocess.run([sys.executable, "-I", str(TIMING)],
                              input=json.dumps(request), capture_output=True,
                              text=True, timeout=600)

    # Red: the answer carries the arm's name, so two arms always "differ".
    def test_the_timing_script_counts_work_and_keeps_the_clock_as_a_note(self):
        run = self.run_script({"name": "run-2", "parameters": {"iters": 2000}})
        self.assertEqual(run.returncode, 0, run.stderr[-600:])
        value = json.loads(run.stdout)
        self.assertEqual(sorted(value), ["output_sha256", "steps"])
        self.assertEqual(value["steps"], 4000)
        self.assertRegex(value["output_sha256"], "^[0-9a-f]{64}$")
        for word in ("arm", "iters", "2000", "run-2"):
            self.assertNotIn(word, run.stdout, "the answer echoes %r" % word)
        self.assertIn("a note, not the answer", run.stderr)
        again = self.run_script({"name": "run-3",
                                 "parameters": {"iters": 2000}})
        self.assertEqual(json.loads(again.stdout), value,
                         "work counted must repeat exactly")

    def test_a_request_the_script_cannot_run_is_a_named_refusal(self):
        """Red: a bad request is a traceback, or a silent zero."""
        for request in ({"parameters": {}}, {"parameters": {"iters": 0}}, {},
                        {"parameters": {"iters": "many"}}):
            with self.subTest(request):
                run = self.run_script(request)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertNotIn("Traceback", run.stderr)

    def test_the_script_digest_is_the_one_a_ruling_registers(self):
        """Red: the digest follows the bytes, so a CRLF checkout gives another value."""
        import hashlib
        text = Path(TIMING).read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(perf_claim.script_digest(TIMING),
                         hashlib.sha256(text).hexdigest())


class Command(unittest.TestCase):
    def test_the_command_runs_as_it_ships(self):
        """Red: the reader only answers with an injected stand-in."""
        with tempfile.TemporaryDirectory(prefix="perf-") as folder:
            database = store_with(folder, "M-6d1f0a2c9b7e4a51", PAIR)
            target = Path(folder) / "claim.json"
            target.write_text(json.dumps(SINGLE), encoding="utf-8")
            run = run_module("perf_claim.py", "check", "--claim", str(target),
                             "--store", str(database))
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            answer = json.loads(run.stdout)
            self.assertEqual(answer["code"], "perf_unpaired")
            self.assertTrue(answer["detail"])
            claim_file = Path(folder) / "live.json"
            claim_file.write_text(json.dumps(live(OK)), encoding="utf-8")
            good = run_module("perf_claim.py", "check", "--claim",
                              str(claim_file), "--store", str(database),
                              "--repo", str(REPO_ROOT))
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            missing = run_module("perf_claim.py", "check", "--claim",
                                 str(Path(folder) / "nowhere.json"),
                                 "--store", str(database))
            self.assertEqual(missing.returncode, 2, missing.stdout)
            self.assertEqual(json.loads(missing.stdout)["code"], "claim_invalid")


if __name__ == "__main__":
    unittest.main()
