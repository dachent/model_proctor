"""The perf-claim reader refuses an unpaired claim through its own code."""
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
TIMING = FIXTURES / "time_pair.py"
SCRIPT_SHA = perf_claim.script_digest(TIMING)
COMMIT = "1c011f4fb183807f7821a0062c615c448f308283"


def changed(**parts):
    """The standing claim with one part of its measurement replaced."""
    document = json.loads(json.dumps(OK))
    document["measurement"].update(parts)
    return document


def store_with(folder, measurement_id, results, attempt=2, discriminating=1,
               refused=None, script_sha=None):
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
            "INSERT INTO measurements (id, definitional_id, attempt_no, script_path, "
            "script_sha256, script_commit, run_by, started_at, ended_at, results, "
            "discriminating, refused_reason) VALUES (?, 'D-2', ?, ?, ?, ?, 'runner', "
            "'2026-12-24T09:00:00Z', '2026-12-24T09:04:00Z', ?, ?, ?)",
            (measurement_id, attempt, "time_pair.py", script_sha or SCRIPT_SHA,
             COMMIT, json.dumps(results), discriminating, refused))
        conn.commit()
    finally:
        conn.close()
    return database


class Claim(unittest.TestCase):
    # Red: an unpaired claim is accepted.
    def test_a_claim_without_a_paired_measurement_is_rejected(self):
        pair = {"arm-a": {"children": 2, "seconds": 9},
                "arm-b": {"children": 2, "seconds": 2}}
        with tempfile.TemporaryDirectory(prefix="perf-") as folder:
            cases = {
                "no measurement": (dict(OK, measurement=None), None,
                                   "no measurement"),
                "nothing at all": ({key: value for key, value in OK.items()
                                    if key != "measurement"}, None,
                                   "no measurement"),
                "no store": (OK, None, "no store"),
                "one arm": (SINGLE, (SINGLE["measurement"]["measurement_id"],
                                     {"arm-a": {"seconds": 9}}), "one candidate"),
                "equal seconds": (EQUAL, (EQUAL["measurement"]["measurement_id"],
                                          {"arm-a": {"children": 2, "seconds": 2},
                                           "arm-b": {"children": 2, "seconds": 2}}),
                                  "equal"),
                "one attempt": (OK, ("M-6d1f0a2c9b7e4a51", pair, 1), "one attempt"),
                "not discriminating": (OK, ("M-6d1f0a2c9b7e4a51", pair, 2, 0),
                                       "discriminating"),
                "refused already": (changed(refused_reason="output_cap"),
                                    ("M-6d1f0a2c9b7e4a51", pair, 2, None,
                                     "output_cap"), "refused"),
                "the same clock for both": (
                    changed(results={"arm-a": {"children": 2, "seconds": 2},
                                     "arm-b": {"children": 3, "seconds": 2}}),
                    ("M-6d1f0a2c9b7e4a51",
                     {"arm-a": {"children": 2, "seconds": 2},
                      "arm-b": {"children": 3, "seconds": 2}}), "equal seconds"),
                "no measured time": (changed(results={"arm-a": {"work": 9},
                                                      "arm-b": {"work": 2}}),
                                     ("M-6d1f0a2c9b7e4a51",
                                      {"arm-a": {"children": 2, "work": 9},
                                       "arm-b": {"children": 2, "work": 2}}),
                                     "no measured time"),
            }
            for index, (name, (document, seed, said)) in enumerate(cases.items()):
                with self.subTest(name):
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
            database = store_with(folder, "M-6d1f0a2c9b7e4a51",
                                  {"arm-a": {"children": 2, "seconds": 9},
                                   "arm-b": {"children": 2, "seconds": 2}})
            answer = perf_claim.claim(OK, store=database)
            self.assertTrue(answer.ok, answer.detail)
            self.assertEqual(answer.measurement_id, "M-6d1f0a2c9b7e4a51")
            self.assertEqual(perf_claim.main(["check", "--claim",
                                              str(FIXTURES / "claim_ok.json"),
                                              "--store", str(database)]), 0)

    # Red: the claim file is believed as it stands -- its ids and its script's
    # digest are never looked up.
    def test_a_claim_that_the_store_does_not_confirm_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="perf-") as folder:
            database = store_with(folder, "M-6d1f0a2c9b7e4a51",
                                  {"arm-a": {"children": 2, "seconds": 9},
                                   "arm-b": {"children": 2, "seconds": 2}})
            for name, document, said in (
                    ("unknown id", changed(measurement_id="M-nope"), "unknown"),
                    ("another script", changed(script_sha256="0" * 64),
                     "the store"),
                    ("no commit", changed(script_commit=None), "commit"),
                    ("a short hash", changed(script_sha256="abc"), "the store")):
                with self.subTest(name):
                    answer = perf_claim.claim(document, store=database)
                    self.assertFalse(answer.ok, name)
                    self.assertIn(said, answer.detail, name)
            refused = store_with(Path(folder) / "refused", "M-refused",
                                 {"arm-a": {"seconds": 9}},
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
    def test_the_timing_script_measures_and_names_no_arm(self):
        run = self.run_script({"name": "run-2", "parameters": {"iters": 2000}})
        self.assertEqual(run.returncode, 0, run.stderr[-600:])
        value = json.loads(run.stdout)
        self.assertEqual(sorted(value), ["children", "seconds"])
        self.assertEqual(value["children"], 2)
        self.assertIsInstance(value["seconds"], int)
        for word in ("arm", "iters", "2000", "run-2"):
            self.assertNotIn(word, run.stdout, "the answer echoes %r" % word)
        # what is printed is the median of the rounds that were measured
        rounds = re.search(r"rounds (\[[^\]]*\]), median (\d+) s", run.stderr)
        self.assertIsNotNone(rounds, run.stderr)
        measured = [int(one) for one in re.findall(r"\d+", rounds.group(1))]
        self.assertEqual(len(measured), 3, run.stderr)
        self.assertEqual(value["seconds"], sorted(measured)[1], run.stderr)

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
            database = store_with(folder, "M-6d1f0a2c9b7e4a51",
                                  {"arm-a": {"children": 2, "seconds": 9},
                                   "arm-b": {"children": 2, "seconds": 2}})
            target = Path(folder) / "claim.json"
            target.write_text(json.dumps(SINGLE), encoding="utf-8")
            run = run_module("perf_claim.py", "check", "--claim", str(target),
                             "--store", str(database))
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            answer = json.loads(run.stdout)
            self.assertEqual(answer["code"], "perf_unpaired")
            self.assertTrue(answer["detail"])
            good = run_module("perf_claim.py", "check", "--claim",
                              str(FIXTURES / "claim_ok.json"),
                              "--store", str(database))
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            missing = run_module("perf_claim.py", "check", "--claim",
                                 str(Path(folder) / "nowhere.json"),
                                 "--store", str(database))
            self.assertEqual(missing.returncode, 2, missing.stdout)
            self.assertEqual(json.loads(missing.stdout)["code"], "claim_invalid")


if __name__ == "__main__":
    unittest.main()
