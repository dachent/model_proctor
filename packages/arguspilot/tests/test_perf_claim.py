"""The performance-claim reader refuses an unpaired claim through its own code."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, import_package, run_module

import_package()
import perf_claim  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "perf"
OK = json.loads((FIXTURES / "claim_ok.json").read_text(encoding="utf-8"))
SINGLE = json.loads((FIXTURES / "claim_single.json").read_text(encoding="utf-8"))
EQUAL = json.loads((FIXTURES / "claim_equal.json").read_text(encoding="utf-8"))
TIMING = FIXTURES / "time_pair.py"


def changed(**parts):
    """The standing claim with one part of its measurement replaced."""
    document = json.loads(json.dumps(OK))
    document["measurement"].update(parts)
    return document


class Claim(unittest.TestCase):
    # Red: an unpaired claim is accepted. (A registered acceptance test carries
    # no docstring: the verbose runner prints the docstring as its own line, and
    # core/seed_runner.py reads the verdict off the line that names the test.)
    def test_a_claim_without_a_paired_measurement_is_rejected(self):
        cases = {
            "no measurement": (dict(OK, measurement=None), "no measurement"),
            "nothing at all": ({key: value for key, value in OK.items()
                                if key != "measurement"}, "no measurement"),
            "one arm": (SINGLE, "one candidate"),
            "equal results": (EQUAL, "equal results"),
            "one attempt": (changed(attempt_no=1), "one attempt"),
            "no attempt": (changed(attempt_no=None), "one attempt"),
            "not discriminating": (changed(discriminating=False),
                                   "discriminating"),
            "never judged": (changed(discriminating=None), "discriminating"),
            "refused already": (changed(refused_reason="output_cap"), "refused"),
        }
        for name, (document, said) in cases.items():
            with self.subTest(name):
                answer = perf_claim.claim(document)
                self.assertFalse(answer.ok, name)
                self.assertEqual(answer.code, "perf_unpaired", name)
                self.assertIn(said, answer.detail, name)

    # Red: every claim is refused.
    def test_a_paired_claim_stands(self):
        answer = perf_claim.claim(OK)
        self.assertTrue(answer.ok, answer.detail)
        self.assertEqual(answer.measurement_id, "M-6d1f0a2c9b7e4a51")
        self.assertEqual(sorted(answer.results), ["arm-a", "arm-b"])
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(perf_claim.main(["check", "--claim",
                                              str(FIXTURES / "claim_ok.json")]), 0)
        self.assertIn('"paired": true', printed.getvalue())

    def test_a_claim_that_cannot_be_traced_to_its_script_is_rejected(self):
        """Red: a number with no script behind it."""
        for name, document in {
            "no measurement id": changed(measurement_id=""),
            "no script hash": changed(script_sha256=None),
            "a short hash": changed(script_sha256="abc123"),
            "no commit": changed(script_commit=None),
        }.items():
            with self.subTest(name):
                answer = perf_claim.claim(document)
                self.assertFalse(answer.ok, name)
                self.assertEqual(answer.code, "perf_unpaired", name)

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
                    perf_claim.claim(document)
                self.assertEqual(caught.exception.code, "claim_invalid", name)


class TimingScript(unittest.TestCase):
    def run_script(self, request):
        return subprocess.run([sys.executable, "-I", str(TIMING)],
                              input=json.dumps(request), capture_output=True,
                              text=True, timeout=300)

    def test_the_timing_script_prints_one_json_value(self):
        """Red: the answer moves between two runs."""
        request = {"name": "run-2", "parameters": {"arm": "arm-b", "iters": 3000}}
        first = self.run_script(request)
        second = self.run_script(request)
        self.assertEqual(first.returncode, 0, first.stderr[-600:])
        value = json.loads(first.stdout)
        self.assertEqual(value, {"arm": "arm-b", "children": 2, "work": 6000})
        self.assertEqual(json.loads(second.stdout), value,
                         "the same candidate must give the same answer twice")
        self.assertIn("two children", first.stderr)
        other = self.run_script({"name": "run-2",
                                 "parameters": {"arm": "arm-a", "iters": 900}})
        self.assertNotEqual(json.loads(other.stdout)["work"], value["work"],
                            "the answer must follow the parameters")

    def test_a_request_the_script_cannot_run_is_a_named_refusal(self):
        """Red: a bad request is a traceback, or a silent zero."""
        for request in ({"parameters": {}}, {"parameters": {"arm": "a", "iters": 0}},
                        {"parameters": {"arm": "", "iters": 5}}, {}):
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
            target = Path(folder) / "claim.json"
            target.write_text(json.dumps(SINGLE), encoding="utf-8")
            run = run_module("perf_claim.py", "check", "--claim", str(target))
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            answer = json.loads(run.stdout)
            self.assertEqual(answer["code"], "perf_unpaired")
            self.assertTrue(answer["detail"])
            self.assertEqual(run_module("perf_claim.py", "check", "--claim",
                                        str(FIXTURES / "claim_ok.json")).returncode,
                             0)
            missing = run_module("perf_claim.py", "check", "--claim",
                                 str(Path(folder) / "nowhere.json"))
            self.assertEqual(missing.returncode, 2, missing.stdout)
            self.assertEqual(json.loads(missing.stdout)["code"], "claim_invalid")


if __name__ == "__main__":
    unittest.main()
