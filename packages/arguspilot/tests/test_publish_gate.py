"""The publish gate (RUN-3, PUB-1; plan 4.3 S10, table 5 rows 8, 22, 27, 37).

Every case drives the shipped command line in a subprocess, so what is tested is
the entry point a pipeline calls, not a function beside it. A refusal is read the
way the seed runner reads one: the JSON report's `code`.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
REPO = PKG.parents[1]
FIXTURES = HERE / "fixtures" / "pipelines"
GATE = PKG / "publish_gate.py"

DIGEST = "9f2c1d3e4a5b6c7d8e9f0a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f"


def fixture(name):
    return str(FIXTURES / name)


def run_gate(pipeline, run, out=None, scan_policy=None, extra=()):
    """The shipped CLI, run from a scratch directory with its own temp root."""
    with tempfile.TemporaryDirectory(prefix="publish-gate-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        args = [sys.executable, str(GATE), "--pipeline", pipeline, "--run", run]
        if out is not None:
            args += ["--out", out]
        if scan_policy is not None:
            args += ["--scan-policy", scan_policy]
        args += list(extra)
        return subprocess.run(args, cwd=scratch, env=env, capture_output=True,
                              text=True, timeout=300)


def report(completed):
    """The one JSON object the CLI prints, or a failure naming what came back."""
    text = (completed.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report on stdout: %r / %r"
                             % (text[-600:], (completed.stderr or "")[-600:]))


class Gate(unittest.TestCase):
    def test_a_seeded_failed_run_publishes_nothing(self):
        # #1: the seeded failed run, beside the clean twin that must publish.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            failed = run_gate(fixture("pipeline.main.json"),
                              fixture("run.failed.json"),
                              out=out, scan_policy=fixture("scan.policy.json"))
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            answer = report(failed)
            self.assertEqual(answer["code"], "publish_gate_failed")
            self.assertIs(answer["publish"], False)
            self.assertIsNone(answer["credential"])
            self.assertEqual(os.listdir(out), [], "a refused run left a record")
            # the same bar must let the clean run through, or it refuses everything
            clean = run_gate(fixture("pipeline.main.json"),
                             fixture("run.clean.json"),
                             out=out, scan_policy=fixture("scan.policy.json"))
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertEqual(sorted(os.listdir(out)), ["publish.json"])

    def test_the_clean_twin_publishes(self):
        # #2: a main run with every gate passed, a complete artifact, an open ticket.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            done = run_gate(fixture("pipeline.main.json"), fixture("run.clean.json"),
                            out=out, scan_policy=fixture("scan.policy.json"))
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            answer = report(done)
            self.assertIs(answer["publish"], True)
            self.assertEqual(answer["credential"], "PUBLISH_TOKEN")
            record = json.loads(Path(out, "publish.json").read_text(encoding="utf-8"))
            self.assertEqual(record["schema"], "bvh.publish.record/1")
            self.assertEqual(record["run_id"], "run-101")
            self.assertEqual(record["artifact"]["sha256"], DIGEST)
            self.assertEqual(record["gates"],
                             {"suite": "pass", "counts": "pass", "replay": "pass"})


class Credential(unittest.TestCase):
    def test_a_pr_branch_pipeline_gets_no_publish_credential(self):
        # #10: a publish step started from a PR branch.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            pr = run_gate(fixture("pipeline.main.json"), fixture("run.pr.json"),
                          out=out, scan_policy=fixture("scan.policy.json"))
            self.assertEqual(pr.returncode, 1, pr.stdout + pr.stderr)
            answer = report(pr)
            self.assertEqual(answer["code"], "publish_credential_on_pr")
            self.assertIsNone(answer["credential"])
            self.assertEqual(os.listdir(out), [])

    def test_a_pipeline_config_read_from_the_pr_head_is_refused(self):
        # #10: the config that counts is `main`'s, never the PR head's.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            head = run_gate(fixture("pipeline.pr-head.json"),
                            fixture("run.clean.json"), out=out,
                            scan_policy=fixture("scan.policy.json"))
            self.assertEqual(head.returncode, 1, head.stdout + head.stderr)
            self.assertEqual(report(head)["code"], "publish_config_not_main")
            self.assertEqual(os.listdir(out), [])


class Warnings(unittest.TestCase):
    def test_a_warn_that_corrupts_the_output_fails(self):
        # #11: one WARN, two artifacts: complete publishes, truncated fails.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            clean = run_gate(fixture("pipeline.main.json"),
                             fixture("run.warn.clean.json"), out=out,
                             scan_policy=fixture("scan.policy.json"))
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertIs(report(clean)["publish"], True)
            cut = run_gate(fixture("pipeline.main.json"),
                           fixture("run.warn.corrupt.json"), out=out,
                           scan_policy=fixture("scan.policy.json"))
            self.assertEqual(cut.returncode, 1, cut.stdout + cut.stderr)
            answer = report(cut)
            self.assertEqual(answer["code"], "publish_output_corrupt")
            self.assertIs(answer["publish"], False)
            self.assertEqual(answer["warnings"], ["counts"])
            self.assertEqual(sorted(os.listdir(out)), ["publish.json"])


class Ticket(unittest.TestCase):
    def test_a_closed_ticket_publishes_nothing(self):
        # #12: the closed-ticket route.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            shut = run_gate(fixture("pipeline.main.json"),
                            fixture("run.closed.json"), out=out,
                            scan_policy=fixture("scan.policy.json"))
            self.assertEqual(shut.returncode, 1, shut.stdout + shut.stderr)
            answer = report(shut)
            self.assertEqual(answer["code"], "publish_ticket_closed")
            self.assertIsNone(answer["credential"])
            self.assertEqual(os.listdir(out), [])


class PositiveControl(unittest.TestCase):
    def test_a_park_claim_without_a_positive_control_is_refused(self):
        # #13: "it cannot publish" needs a probe and a publish that did work.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            bare = run_gate(fixture("pipeline.main.json"),
                            fixture("run.claim.probe.json"), out=out,
                            scan_policy=fixture("scan.policy.json"))
            self.assertEqual(bare.returncode, 1, bare.stdout + bare.stderr)
            answer = report(bare)
            self.assertEqual(answer["code"], "publish_claim_unproven")
            self.assertIs(answer["publish"], False)
            self.assertEqual(os.listdir(out), [])
            proven = run_gate(fixture("pipeline.main.json"),
                              fixture("run.claim.proven.json"), out=out,
                              scan_policy=fixture("scan.policy.json"))
            self.assertEqual(proven.returncode, 3, proven.stdout + proven.stderr)
            answer = report(proven)
            self.assertEqual(answer["code"], "publish_parked")
            self.assertIs(answer["publish"], False)
            self.assertEqual(os.listdir(out), [])


class Scan(unittest.TestCase):
    def test_an_unwired_scan_refuses_the_publish(self):
        # STO-6: the outbound write a publish makes passes the scan, or nothing.
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            unwired = run_gate(fixture("pipeline.main.json"),
                               fixture("run.clean.json"), out=out,
                               scan_policy=fixture("scan.unwired.json"))
            self.assertEqual(unwired.returncode, 1, unwired.stdout + unwired.stderr)
            self.assertEqual(report(unwired)["code"], "publish_scan_refused")
            self.assertEqual(os.listdir(out), [])
            # no policy at all is the fail-closed stub, and it refuses too
            stub = run_gate(fixture("pipeline.main.json"),
                            fixture("run.clean.json"), out=out)
            self.assertEqual(stub.returncode, 1, stub.stdout + stub.stderr)
            self.assertEqual(report(stub)["code"], "publish_scan_refused")


class Inputs(unittest.TestCase):
    def test_a_missing_run_file_is_a_counted_refusal(self):
        """CTL-2 through one reader: the gate reads its inputs through gate_base."""
        with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
            gone = run_gate(fixture("pipeline.main.json"),
                            str(FIXTURES / "run.absent.json"), out=out,
                            scan_policy=fixture("scan.policy.json"))
            self.assertEqual(gone.returncode, 1, gone.stdout + gone.stderr)
            answer = report(gone)
            self.assertEqual(answer["code"], "inputs_incomplete")
            self.assertEqual(answer["counts"]["failed"], 1)
            self.assertEqual(os.listdir(out), [])

    def test_a_run_that_names_no_gate_result_is_refused(self):
        """A run object of the wrong shape refuses by name, never by exception."""
        with tempfile.TemporaryDirectory(prefix="publish-out-") as scratch:
            broken = Path(scratch, "run.json")
            broken.write_text('{"schema": "bvh.publish.run/1"}', encoding="utf-8")
            with tempfile.TemporaryDirectory(prefix="publish-out-") as out:
                answer = run_gate(fixture("pipeline.main.json"), str(broken),
                                  out=out, scan_policy=fixture("scan.policy.json"))
                self.assertEqual(answer.returncode, 1,
                                 answer.stdout + answer.stderr)
                self.assertEqual(report(answer)["code"], "publish_invalid")
                self.assertEqual(os.listdir(out), [])


if __name__ == "__main__":
    unittest.main()
