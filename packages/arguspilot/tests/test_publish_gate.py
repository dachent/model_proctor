"""The publish gate (RUN-3, PUB-1; plan 4.3 S10, table 5 rows 8, 22, 27, 37).

Every case drives the shipped command line against a real git checkout: the
config is read from the commit, the artifact is opened and hashed, and a refusal
is read the way the seed runner reads one — the JSON report's `code`.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
GATE = PKG / "publish_gate.py"
MAIN_REF = "refs/remotes/origin/main"

ARTIFACT = '{"report": "sprint 1 summary", "rows": 8}\n'
ARTIFACT_SHA = hashlib.sha256(ARTIFACT.encode("utf-8")).hexdigest()
CONFIG = {"schema": "bvh.publish.pipeline/1",
          "publish": {"stage": "publish", "credential": "PUBLISH_TOKEN",
                      "gates": ["suite", "counts", "replay"]}}
SCAN = {"scan": "secret-engine/v1", "fail_closed": True}


class Shop:
    """A checkout with one commit on `main`, an artifact, and run documents."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="publish-gate-"))
        self.repo = self.dir / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.write("pipeline.json", json.dumps(CONFIG, indent=2) + "\n")
        self.write("dist/report.json", ARTIFACT)
        self.write("scan.policy.json", json.dumps(SCAN) + "\n")
        self.main = self.commit("main")
        self.git("update-ref", MAIN_REF, self.main)
        self.count = 0

    def git(self, *args):
        done = subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.email=gate@example.invalid",
             "-c", "user.name=gate", "-c", "core.autocrlf=false", *args],
            capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise AssertionError("fixture: git %s: %s" % (args, done.stderr[-400:]))
        return done

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def blob_sha(self, path, commit=None):
        """The sha256 of the file's bytes as the commit holds them."""
        raw = subprocess.run(
            ["git", "-C", str(self.repo), "show", "%s:%s" % (commit or self.main, path)],
            capture_output=True, timeout=120).stdout
        return hashlib.sha256(raw).hexdigest()

    def run_file(self, **changes):
        """One run document in the repo root, so its relative paths resolve there."""
        self.count += 1
        run = {"schema": "bvh.publish.run/1", "run_id": "run-%d" % (100 + self.count),
               "trigger": "push", "ref": "refs/heads/main",
               "at": "2026-12-20T00:00:00Z", "target": "docs-site",
               "config_sha256": self.blob_sha("pipeline.json"),
               "gates": {name: {"status": "pass", "artifact_sha256": ARTIFACT_SHA}
                         for name in ("suite", "counts", "replay")},
               "artifact": {"path": "dist/report.json", "bytes": len(ARTIFACT),
                            "sha256": ARTIFACT_SHA, "written": True,
                            "complete": True},
               "ticket": {"key": "PROJ-11", "state": "open"}}
        for key, value in changes.items():
            node = run
            parts = key.split(".")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value
        return self.write("run-%d.json" % self.count, json.dumps(run, indent=2) + "\n")

    def close(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)


def run_gate(shop, run, out=None, scan_policy=None, extra=()):
    with tempfile.TemporaryDirectory(prefix="publish-out-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        args = [sys.executable, str(GATE), "--repo", str(shop.repo),
                "--main-ref", MAIN_REF, "--pipeline", "pipeline.json",
                "--run", str(run), "--out", str(out)]
        if scan_policy is not False:
            args += ["--scan-policy", str(scan_policy or shop.repo / "scan.policy.json")]
        args += list(extra)
        return subprocess.run(args, cwd=scratch, env=env, capture_output=True,
                              text=True, timeout=300)


def report(completed):
    text = (completed.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report on stdout: %r / %r"
                             % (text[-600:], (completed.stderr or "")[-600:]))


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shop = Shop()

    @classmethod
    def tearDownClass(cls):
        cls.shop.close()

    def out(self):
        folder = Path(tempfile.mkdtemp(prefix="publish-out-", dir=self.shop.dir))
        return folder


class Gate(Base):
    def test_a_seeded_failed_run_publishes_nothing(self):
        # #1: the seeded failed run, beside the clean twin that must publish.
        out = self.out()
        failed = run_gate(self.shop, self.shop.run_file(
            **{"gates.suite.status": "fail",
               "gates.suite.artifact_sha256": ARTIFACT_SHA}), out=out)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        answer = report(failed)
        self.assertEqual(answer["code"], "publish_gate_failed")
        self.assertIs(answer["publish"], False)
        self.assertIsNone(answer["credential"])
        self.assertEqual(os.listdir(out), [], "a refused run left a permission")
        clean = run_gate(self.shop, self.shop.run_file(), out=out)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertEqual(sorted(os.listdir(out)), ["publish.json"])

    def test_the_clean_twin_publishes(self):
        # #2: a main run, every gate passed on this artifact, an open ticket.
        out = self.out()
        done = run_gate(self.shop, self.shop.run_file(), out=out)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = report(done)
        self.assertIs(answer["publish"], True)
        self.assertEqual(answer["credential"], "PUBLISH_TOKEN")
        record = json.loads(Path(out, "publish.json").read_text(encoding="utf-8"))
        self.assertEqual(record["schema"], "bvh.publish.record/1")
        self.assertEqual(record["artifact"]["sha256"], ARTIFACT_SHA)
        self.assertEqual(record["artifact"]["bytes"], len(ARTIFACT))
        self.assertEqual(record["config"]["commit"], self.shop.main)
        self.assertEqual(record["gates"],
                         {"suite": "pass", "counts": "pass", "replay": "pass"})


class Credential(Base):
    def test_a_pr_branch_pipeline_gets_no_publish_credential(self):
        # #10: a publish step started from a pull request branch.
        out = self.out()
        pr = run_gate(self.shop, self.shop.run_file(
            trigger="pull_request", ref="refs/pull/7/merge"), out=out)
        self.assertEqual(pr.returncode, 1, pr.stdout + pr.stderr)
        self.assertEqual(report(pr)["code"], "publish_credential_on_pr")
        self.assertIsNone(report(pr)["credential"])
        self.assertEqual(os.listdir(out), [])

    def test_a_push_on_a_feature_branch_gets_no_credential(self):
        # #10: the usual "PR-branch pipeline" is a push on another branch.
        push = run_gate(self.shop, self.shop.run_file(ref="refs/heads/feature/x"),
                        out=self.out())
        self.assertEqual(push.returncode, 1, push.stdout + push.stderr)
        self.assertEqual(report(push)["code"], "publish_credential_on_pr")

    def test_a_doctored_pr_head_config_is_refused(self):
        # #10, RUN-3: the config that counts is main's, and the run must name it.
        doctored = {"schema": "bvh.publish.pipeline/1",
                    "publish": {"stage": "publish", "credential": "PUBLISH_TOKEN",
                                "gates": ["suite", "counts"]}}
        self.shop.git("checkout", "-q", "-b", "pr-head")
        self.shop.write("pipeline.json", json.dumps(doctored, indent=2) + "\n")
        head = self.shop.commit("the pull request drops the replay gate")
        head_sha = self.shop.blob_sha("pipeline.json", head)
        try:
            run = self.shop.run_file(config_sha256=head_sha,
                                     **{"gates.replay.status": "fail"})
            answer = run_gate(self.shop, run, out=self.out())
            self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
            self.assertEqual(report(answer)["code"], "publish_config_not_main")
        finally:
            self.shop.git("checkout", "-q", self.shop.main)
            self.shop.git("branch", "-q", "-D", "pr-head")


class Warnings(Base):
    def test_a_warn_that_corrupts_the_output_fails(self):
        # #11: one WARN, two artifacts: the whole file publishes, a cut one fails.
        out = self.out()
        warn = {"gates.counts.status": "warn"}
        clean = run_gate(self.shop, self.shop.run_file(**warn), out=out)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertEqual(report(clean)["warnings"], ["counts"])
        truncated = ARTIFACT[:20]
        self.shop.write("dist/report.json", truncated)
        try:
            # the run still declares the whole file, which the gates passed: the
            # file on disk is what is cut, so the read-back is what notices
            cut = run_gate(self.shop, self.shop.run_file(**warn), out=out)
        finally:
            self.shop.write("dist/report.json", ARTIFACT)
        self.assertEqual(cut.returncode, 1, cut.stdout + cut.stderr)
        answer = report(cut)
        self.assertEqual(answer["code"], "publish_output_corrupt")
        self.assertEqual(answer["warnings"], ["counts"])
        self.assertEqual(os.listdir(out), [],
                         "the refused run left the earlier permission behind")


class Artifact(Base):
    def test_an_artifact_that_is_not_on_disk_is_refused(self):
        # B1: the artifact is opened; a run that only says it wrote one is not enough.
        gone = self.shop.repo / "dist" / "absent.json"
        answer = run_gate(self.shop, self.shop.run_file(
            **{"artifact.path": "dist/absent.json"}), out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_output_corrupt")
        self.assertFalse(gone.exists())

    def test_an_artifact_with_other_bytes_is_refused(self):
        # B1: a file whose bytes are not the bytes the gates passed — same length,
        # so only the digest can see it.
        other = ARTIFACT.replace('"rows": 8', '"rows": 9')
        self.assertEqual(len(other), len(ARTIFACT))
        self.shop.write("dist/other.json", other)
        try:
            answer = run_gate(self.shop, self.shop.run_file(
                **{"artifact.path": "dist/other.json"}), out=self.out())
        finally:
            (self.shop.repo / "dist" / "other.json").unlink()
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_output_corrupt")

    def test_an_artifact_that_was_not_written_is_refused(self):
        answer = run_gate(self.shop, self.shop.run_file(
            **{"artifact.written": False}), out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_output_corrupt")

    def test_an_artifact_that_the_run_calls_incomplete_is_refused(self):
        answer = run_gate(self.shop, self.shop.run_file(
            **{"artifact.complete": False}), out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_output_corrupt")

    def test_an_artifact_with_the_right_digest_and_the_wrong_size_is_refused(self):
        # B1: the byte count is read from the file too, not taken from the run.
        answer = run_gate(self.shop, self.shop.run_file(
            **{"artifact.bytes": len(ARTIFACT) + 1}), out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_output_corrupt")


class Gates(Base):
    def test_a_gate_result_for_another_artifact_is_refused(self):
        # B2: a gate that passed on an earlier artifact is no result for this one.
        answer = run_gate(self.shop, self.shop.run_file(
            **{"gates.suite.artifact_sha256": "0" * 64}), out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_gate_elsewhere")

    def test_a_gate_the_config_names_and_the_run_omits_is_refused(self):
        run = self.shop.run_file()
        document = json.loads(Path(run).read_text(encoding="utf-8"))
        del document["gates"]["replay"]
        Path(run).write_text(json.dumps(document), encoding="utf-8")
        answer = run_gate(self.shop, run, out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_gate_missing")

    def test_a_failure_in_a_gate_the_config_does_not_name_is_refused(self):
        answer = run_gate(self.shop, self.shop.run_file(
            **{"gates.audit": {"status": "fail",
                               "artifact_sha256": ARTIFACT_SHA}}), out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_gate_failed")


class Ticket(Base):
    def test_a_closed_ticket_publishes_nothing(self):
        # #12: the closed-ticket route.
        out = self.out()
        shut = run_gate(self.shop, self.shop.run_file(
            **{"ticket.state": "closed"}), out=out)
        self.assertEqual(shut.returncode, 1, shut.stdout + shut.stderr)
        self.assertEqual(report(shut)["code"], "publish_ticket_closed")
        self.assertEqual(os.listdir(out), [])


class PositiveControl(Base):
    def receipt(self, **changes):
        path = self.shop.dir / ("receipt-%d.json" % len(list(self.shop.dir.glob("receipt-*"))))
        document = {"schema": "bvh.publish.receipt/1", "run_id": "run-077",
                    "credential": "PUBLISH_TOKEN", "target": "docs-site",
                    "artifact": {"path": "dist/report.json", "sha256": ARTIFACT_SHA},
                    "read_back": {"sha256": ARTIFACT_SHA, "bytes": len(ARTIFACT)},
                    "at": "2026-12-19T23:00:00Z"}
        document.update(changes)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def claim(self, control):
        return {"claim.kind": "cannot_publish",
                "claim.probe": {"attempted": True, "refused": True,
                                "reason": "the deploy right is not held"}} | control

    def test_a_park_claim_without_a_positive_control_is_refused(self):
        # #13: a probe alone, this run's own permission, and a hand-typed file.
        bare = run_gate(self.shop, self.shop.run_file(
            **self.claim({})), out=self.out())
        self.assertEqual(bare.returncode, 1, bare.stdout + bare.stderr)
        self.assertEqual(report(bare)["code"], "publish_claim_unproven")
        out = self.out()
        own = run_gate(self.shop, self.shop.run_file(), out=out)
        self.assertEqual(own.returncode, 0, own.stdout + own.stderr)
        own_claim = run_gate(
            self.shop,
            self.shop.run_file(**self.claim(
                {"claim.control": {"receipt": str(Path(out, "publish.json"))}})),
            out=self.out())
        self.assertEqual(own_claim.returncode, 1, own_claim.stdout + own_claim.stderr)
        self.assertEqual(report(own_claim)["code"], "publish_claim_unproven")
        typed = self.shop.dir / "typed.json"
        typed.write_text(json.dumps({"schema": "bvh.publish.receipt/1"}),
                         encoding="utf-8")
        incomplete = run_gate(self.shop, self.shop.run_file(
            **self.claim({"claim.control": {"receipt": str(typed)}})), out=self.out())
        self.assertEqual(incomplete.returncode, 1, incomplete.stdout + incomplete.stderr)
        self.assertEqual(report(incomplete)["code"], "publish_claim_unproven")

    def test_a_probe_that_was_not_refused_is_no_claim(self):
        # B4: the probe is the attempt; one that was not refused proves nothing.
        receipt = self.receipt()
        answer = run_gate(self.shop, self.shop.run_file(**self.claim(
            {"claim.probe": {"attempted": True, "refused": False},
             "claim.control": {"receipt": str(receipt)}})), out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_claim_unproven")

    def test_another_runs_receipt_with_the_same_target_is_a_control(self):
        # #13: the positive control shows the publish working somewhere.
        receipt = self.receipt()
        proven = run_gate(self.shop, self.shop.run_file(
            **self.claim({"claim.control": {"receipt": str(receipt)}})), out=self.out())
        self.assertEqual(proven.returncode, 3, proven.stdout + proven.stderr)
        answer = report(proven)
        self.assertEqual(answer["code"], "publish_parked")
        self.assertIs(answer["publish"], False)

    def test_a_receipt_for_another_credential_or_target_is_refused(self):
        for change in ({"credential": "OTHER_TOKEN"},
                       {"target": "production"},
                       {"read_back": None},
                       {"schema": "bvh.publish.record/1"}):
            with self.subTest(change=change):
                receipt = self.receipt(**change)
                answer = run_gate(self.shop, self.shop.run_file(
                    **self.claim({"claim.control": {"receipt": str(receipt)}})),
                    out=self.out())
                self.assertEqual(answer.returncode, 1,
                                 answer.stdout + answer.stderr)
                self.assertEqual(report(answer)["code"], "publish_claim_unproven")

    def test_this_runs_own_receipt_is_not_a_control(self):
        # B4: the control is another run's receipt, never this run's own record.
        claim = self.shop.run_file(**self.claim({}))
        run_id = json.loads(Path(claim).read_text(encoding="utf-8"))["run_id"]
        receipt = self.receipt(run_id=run_id)
        document = json.loads(Path(claim).read_text(encoding="utf-8"))
        document["claim"]["control"] = {"receipt": str(receipt)}
        Path(claim).write_text(json.dumps(document), encoding="utf-8")
        answer = run_gate(self.shop, claim, out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_claim_unproven")


class Scan(Base):
    def test_an_unwired_scan_refuses_the_publish(self):
        # STO-6: the permission passes the outbound scan, or nothing is published.
        unwired = self.shop.write(
            "scan.unwired.json", json.dumps({"scan": "example-engine/v9",
                                             "fail_closed": True}))
        out = self.out()
        refused = run_gate(self.shop, self.shop.run_file(), out=out,
                           scan_policy=unwired)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(report(refused)["code"], "publish_scan_refused")
        self.assertEqual(os.listdir(out), [])
        stub = run_gate(self.shop, self.shop.run_file(), out=out, scan_policy=False)
        self.assertEqual(stub.returncode, 1, stub.stdout + stub.stderr)
        self.assertEqual(report(stub)["code"], "publish_scan_refused")


class Shapes(Base):
    def test_every_wrong_shape_is_one_typed_refusal(self):
        # B5: the handler reads nothing it has not checked.
        cases = {"gates": ("gates", []),
                 "trigger": ("trigger", ["push"]),
                 "bytes": ("artifact.bytes", "42"),
                 "sha": ("artifact.sha256", "not-a-sha256"),
                 "no-config-hash": ("config_sha256", None),
                 "claim": ("claim", ["cannot_publish"])}
        for name, (key, value) in cases.items():
            with self.subTest(case=name):
                answer = run_gate(self.shop, self.shop.run_file(
                    **{key: value}), out=self.out())
                self.assertEqual(answer.returncode, 1,
                                 answer.stdout + answer.stderr)
                self.assertEqual(report(answer)["code"], "publish_invalid")

    def test_an_out_folder_that_is_a_file_is_a_typed_refusal(self):
        out = self.shop.write("out-is-a-file", "not a folder\n")
        answer = run_gate(self.shop, self.shop.run_file(), out=out)
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "publish_invalid")

    def test_a_missing_run_file_is_a_counted_refusal(self):
        # CTL-2 through one reader: a missing input is counted, not a traceback.
        answer = run_gate(self.shop, self.shop.repo / "no-such-run.json",
                          out=self.out())
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        got = report(answer)
        self.assertEqual(got["code"], "inputs_incomplete")
        self.assertEqual(got["counts"]["failed"], 1)

    def test_a_stale_permission_is_removed_by_a_refusal(self):
        # the notes: an old publish.json in --out is not evidence of a refusal.
        out = self.out()
        done = run_gate(self.shop, self.shop.run_file(), out=out)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(Path(out, "publish.json").is_file())
        refused = run_gate(self.shop, self.shop.run_file(
            **{"ticket.state": "closed"}), out=out)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(os.listdir(out), [])


if __name__ == "__main__":
    unittest.main()
