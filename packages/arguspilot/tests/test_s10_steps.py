"""P10 (G9): steps 7 to 10 of the ordinary run, through the shipped commands.

The producer writes the four replay files three times -- A, its repeat and B -- and
an honest sprint carries those bytes. Then, in the order the step's section D
gives them: `collect`, `ab_verdict gate`, `sprint_ab store` with an owner's waiver,
and `ab_verdict done`. The same sprint with one changed fact is refused at the
gate.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package

import_package()
CORE_TESTS = REPO_ROOT / "core" / "tests"
if str(CORE_TESTS) not in sys.path:
    sys.path.insert(0, str(CORE_TESTS))

import ab_acceptance_lib as lib  # noqa: E402
from ab_acceptance_lib import (BASKET, CI, PINNED, R1, R3, Evidence,  # noqa: E402
                               host_run, tests)

import replay_outputs  # noqa: E402

CORPUS = REPO_ROOT / "packages" / "arguspilot" / "replay_corpus" / "fixtures"
PY = sys.executable


DETECTORS = Path(__file__).resolve().parent / "fixtures" / "replay"
if str(DETECTORS) not in sys.path:
    sys.path.insert(0, str(DETECTORS))


def produced(folder):
    """One produce run's bytes, under the two paths the sprint manifest names.

    The corpus is the tests' own unit corpus with a detector that fires where the
    expectation says it must, so the four files are whole PASS documents: the
    shipped corpus has no detector for R1 or R3 yet, and a family nobody measured
    writes `not_measured`, which is not a pass.
    """
    import _corpus
    corpus = _corpus.write(Path(folder).parent / (Path(folder).name + "-corpus"),
                           expectations=_corpus.expectations())
    replay_outputs.produce(corpus, folder,
                           detectors={"R1": "detectors:fires",
                                      "R3": "detectors:fires"},
                           detector_dirs=[str(DETECTORS)])
    return {R1: (Path(folder) / replay_outputs.OUTPUT_PATHS["R1"]).read_bytes(),
            R3: (Path(folder) / replay_outputs.OUTPUT_PATHS["R3"]).read_bytes()}


def setUpModule():
    lib.shop()


def tearDownModule():
    lib.close_shop()


class Steps(unittest.TestCase):
    maxDiff = None

    def sprint(self, outputs, change=None):
        """An honest A/B whose three arms carry `outputs`; `change` alters B."""
        shop = lib.shop()
        line = shop.line().pr(11, {"src/basket.py": "def add():\n    return 7\n"})
        one = Evidence(line).host(host_run(7001, CI, "success", start=2),
                                  host_run(8001, PINNED, "success", start=1))
        for arm, data in (("a", outputs), ("r", outputs), ("b", dict(outputs))):
            getattr(one, arm)["outputs"] = dict(data)
        if change is not None:
            path, data = change
            one.b["outputs"][path] = data
        shop.flush()
        return one

    def test_the_ordinary_run_from_the_outputs_to_the_done(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="s10-steps-") as folder:
            root = Path(folder)
            first = produced(root / "a")
            again = produced(root / "r")
            third = produced(root / "b")
            self.assertEqual(first, again, "two runs on one tree differ")
            self.assertEqual(first, third)
            scenario = self.sprint(first)
            self.assertEqual(scenario.collect().exit, 0)
            gate = subprocess.run(
                [PY, "-B", str(PKG / "ab_verdict.py"), "gate", "--record",
                 str(scenario.record), "--json-out", str(root / "gate.json")],
                capture_output=True, text=True, timeout=600, env=lib.ENV)
            self.assertEqual(gate.returncode, 0, gate.stdout[-1500:] + gate.stderr)
            answer = json.loads((root / "gate.json").read_text(encoding="utf-8"))
            self.assertEqual(answer["outputs"][0]["state"], "PASS", answer)

            # store, with the owner's waiver for the one item that needs it
            database = lib.shop().database()
            record = json.loads(Path(scenario.record).read_text(encoding="utf-8"))
            candidate = record["facts"]["runs"]["candidate"]
            stored = subprocess.run(
                [PY, "-B", str(REPO_ROOT / "core" / "sprint_ab.py"), "store",
                 str(scenario.record), "--state", str(database),
                 "--verdict-id", "V-1"], capture_output=True, text=True,
                timeout=600, env=lib.ENV)
            self.assertEqual(stored.returncode, 0, stored.stdout[-800:] +
                             stored.stderr[-800:])

            asked = subprocess.run(
                [PY, "-B", str(PKG / "ab_verdict.py"), "done",
                 "--state", str(database), "--sprint", "s1",
                 "--tree", candidate["tree_sha"], "--manifest",
                 candidate["manifest_sha256"]],
                capture_output=True, text=True, timeout=600, env=lib.ENV)
            self.assertEqual(asked.returncode, 0,
                             asked.stdout[-800:] + asked.stderr[-800:])
            done = json.loads(asked.stdout)
            self.assertTrue(done["may_close"], done)
            self.assertEqual(done["verdict"], "NO OUTPUT CHANGE", done)

    def test_one_changed_fact_is_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="s10-steps-") as folder:
            root = Path(folder)
            outputs = produced(root / "a")
            changed = dict(outputs)
            path = R3
            changed[path] = outputs[path] + b"\n"
            scenario = self.sprint(outputs, change=(path, changed[path]))
            self.assertEqual(scenario.collect().exit, 0)
            gate = subprocess.run(
                [PY, "-B", str(PKG / "ab_verdict.py"), "gate", "--record",
                 str(scenario.record)], capture_output=True, text=True,
                timeout=600, env=lib.ENV)
            self.assertEqual(gate.returncode, 1, gate.stdout[-1500:])
            self.assertIn(path, gate.stdout)


if __name__ == "__main__":
    unittest.main()
