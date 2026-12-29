"""The publish gate (RUN-3, PUB-1; plan 4.3 S10, table 5 rows 8, 22, 27, 37).

Most cases call the shipped `main()` in this process and read the one JSON object
it prints; four cases run the real command line, because a shell is what a
pipeline does (clean, failed, park, missing input). Everything of consequence —
the config read from git, the artifact hashed, the receipt, the ref forms — is
the same code either way.
"""
import contextlib
import hashlib
import io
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

if str(PKG) not in sys.path:
    sys.path.insert(0, str(PKG))
import publish_gate  # noqa: E402

ARTIFACT = '{"report": "sprint 1 summary", "rows": 8}\n'
ARTIFACT_SHA = hashlib.sha256(ARTIFACT.encode("utf-8")).hexdigest()
CONFIG = {"schema": "bvh.publish.pipeline/1",
          "publish": {"stage": "publish", "credential": "PUBLISH_TOKEN",
                      "gates": ["suite", "counts", "replay"]}}
SCAN = {"scan": "secret-engine/v1", "fail_closed": True}


class Shop:
    """A checkout with one commit on the remote main ref, and run documents."""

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
        self._blobs = {}
        self.count = 0

    def git(self, *args):
        done = subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.email=gate@example.invalid",
             "-c", "user.name=gate", "-c", "core.autocrlf=false", *args],
            capture_output=True, text=True, timeout=120,
            env=publish_gate.git_env())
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
        """The sha256 of the file's bytes as the commit holds them, read once."""
        key = (path, commit or self.main)
        if key not in self._blobs:
            raw = subprocess.run(
                ["git", "-C", str(self.repo), "show",
                 "%s:%s" % (key[1], path)],
                capture_output=True, timeout=120,
                env=publish_gate.git_env()).stdout
            self._blobs[key] = hashlib.sha256(raw).hexdigest()
        return self._blobs[key]

    def run_file(self, **changes):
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

    def folder(self, name="out"):
        return Path(tempfile.mkdtemp(prefix=name + "-", dir=self.dir))

    def close(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)


_SHOP = None


def shop():
    global _SHOP
    if _SHOP is None:
        _SHOP = Shop()
    return _SHOP


def tearDownModule():
    global _SHOP
    if _SHOP is not None:
        _SHOP.close()
        _SHOP = None


def argv_for(run, out, main_ref=MAIN_REF, scan=True, extra=()):
    args = ["--repo", str(shop().repo), "--main-ref", main_ref,
            "--pipeline", "pipeline.json", "--run", str(run), "--out", str(out)]
    if scan is True:
        args += ["--scan-policy", str(shop().repo / "scan.policy.json")]
    elif scan:
        args += ["--scan-policy", str(scan)]
    return args + list(extra)


def gate(run, out=None, main_ref=MAIN_REF, scan=True, extra=()):
    """(exit code, report) from the shipped main(), in this process."""
    out = out or shop().folder()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = publish_gate.main(argv_for(run, out, main_ref, scan, extra))
    text = buffer.getvalue().strip()
    try:
        return code, json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report printed: %r" % (text[-600:],))


def cli(*args):
    """The real command line, for the four cases that need a shell."""
    with tempfile.TemporaryDirectory(prefix="publish-cli-") as scratch:
        env = dict(publish_gate.git_env(), TEMP=scratch, TMP=scratch,
                   TMPDIR=scratch, PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(GATE), *args], cwd=scratch,
                              env=env, capture_output=True, text=True, timeout=300)


def cli_report(completed):
    text = (completed.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report on stdout: %r / %r"
                             % (text[-600:], (completed.stderr or "")[-600:]))


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shop()

    def out(self):
        return shop().folder()


class Gate(Base):
    def test_a_seeded_failed_run_publishes_nothing(self):
        # #1: the seeded failed run, beside the clean twin that must publish.
        out = self.out()
        code, answer = gate(shop().run_file(**{"gates.suite.status": "fail"}), out)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_gate_failed")
        self.assertIs(answer["publish"], False)
        self.assertIsNone(answer["credential"])
        self.assertEqual(os.listdir(out), [])
        code, answer = gate(shop().run_file(), out)
        self.assertEqual(code, 0, answer)
        self.assertEqual(sorted(os.listdir(out)), ["publish.json"])

    def test_the_clean_twin_publishes(self):
        # #2: a main run, every gate passed on this artifact, an open ticket.
        out = self.out()
        run = shop().run_file()
        got = cli(*argv_for(run, out))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        answer = cli_report(got)
        self.assertIs(answer["publish"], True)
        self.assertEqual(answer["credential"], "PUBLISH_TOKEN")
        record = json.loads(Path(out, "publish.json").read_text(encoding="utf-8"))
        self.assertEqual(record["schema"], "bvh.publish.record/1")
        self.assertEqual(record["run_id"],
                         json.loads(Path(run).read_text(encoding="utf-8"))["run_id"])
        self.assertEqual(record["artifact"]["sha256"], ARTIFACT_SHA)
        self.assertEqual(record["artifact"]["bytes"], len(ARTIFACT))
        self.assertEqual(record["config"]["commit"], shop().main)
        self.assertIn("gated_at", record)
        self.assertRegex(record["gated_at"], r"^\d{4}-\d\d-\d\dT.*\+00:00$|Z$")


class Ref(Base):
    def test_only_a_full_remote_tracking_ref_of_the_named_branch_is_resolved(self):
        # ruling 1: HEAD, a tag, a sha, a plain branch or another branch's ref.
        run = shop().run_file()
        for form in ("HEAD", "origin/main", "main", "refs/heads/main",
                     shop().main, "refs/remotes/origin/pr-head",
                     "refs/tags/main"):
            with self.subTest(form=form):
                code, answer = gate(run, main_ref=form)
                self.assertEqual(code, 1, answer)
                self.assertIn(answer["code"],
                              ("publish_ref_invalid", "publish_config_unreadable"))
        shop().git("tag", "main", shop().main)
        try:
            code, answer = gate(run, main_ref="refs/tags/main")
            self.assertEqual(code, 1, answer)
            self.assertEqual(answer["code"], "publish_ref_invalid")
        finally:
            shop().git("tag", "-d", "main")
        code, answer = gate(run, main_ref=MAIN_REF)
        self.assertEqual(code, 0, answer)

    def test_an_inherited_git_dir_does_not_change_the_answer(self):
        # ruling 2: GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE point elsewhere.
        run = shop().run_file()
        other = shop().folder("elsewhere")
        (other / "repo").mkdir()
        subprocess.run(["git", "-C", str(other / "repo"), "init", "-q"],
                       capture_output=True, env=publish_gate.git_env(), timeout=120)
        poisoned = dict(publish_gate.git_env(),
                        GIT_DIR=str(other / "repo" / ".git"),
                        GIT_WORK_TREE=str(other / "repo"),
                        GIT_INDEX_FILE=str(other / "repo" / ".git" / "index"))
        honest = gate(run)[1]
        buffer = io.StringIO()
        saved = dict(os.environ)
        try:
            os.environ.update({key: value for key, value in poisoned.items()
                               if key.startswith("GIT_")})
            with contextlib.redirect_stdout(buffer):
                publish_gate.main(argv_for(run, self.out()))
        finally:
            os.environ.clear()
            os.environ.update(saved)
        poisoned_answer = json.loads(buffer.getvalue())
        for key in ("ok", "publish", "code", "run_id", "config_sha256",
                    "config_commit"):
            self.assertEqual(poisoned_answer[key], honest[key], key)


class Credential(Base):
    def test_a_pr_branch_pipeline_gets_no_publish_credential(self):
        # #10: a publish step started from a pull request branch.
        out = self.out()
        run = shop().run_file(trigger="pull_request", ref="refs/pull/7/merge")
        got = cli(*argv_for(run, out))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(cli_report(got)["code"], "publish_credential_on_pr")
        self.assertEqual(os.listdir(out), [])

    def test_a_pull_request_trigger_on_main_is_still_no_publish(self):
        # ruling 9: the trigger alone decides, whatever the ref says.
        code, answer = gate(shop().run_file(trigger="pull_request",
                                            ref="refs/heads/main"))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_credential_on_pr")

    def test_a_push_on_a_feature_branch_gets_no_credential(self):
        code, answer = gate(shop().run_file(ref="refs/heads/feature/x"))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_credential_on_pr")

    def test_a_doctored_pr_head_config_is_refused(self):
        # #10, RUN-3: the config that counts is main's, and the run must name it.
        doctored = {"schema": "bvh.publish.pipeline/1",
                    "publish": {"stage": "publish", "credential": "PUBLISH_TOKEN",
                                "gates": ["suite", "counts"]}}
        shop().git("checkout", "-q", "-b", "pr-head")
        shop().write("pipeline.json", json.dumps(doctored, indent=2) + "\n")
        head = shop().commit("the pull request drops the replay gate")
        head_sha = shop().blob_sha("pipeline.json", head)
        try:
            run = shop().run_file(config_sha256=head_sha,
                                  **{"gates.replay.status": "fail"})
            code, answer = gate(run)
            self.assertEqual(code, 1, answer)
            self.assertEqual(answer["code"], "publish_config_not_main")
        finally:
            shop().git("checkout", "-q", shop().main)
            shop().git("branch", "-q", "-D", "pr-head")


class Warnings(Base):
    def test_a_warn_that_corrupts_the_output_fails(self):
        # #11: one WARN, two artifacts: the whole file publishes, a cut one fails.
        warn = {"gates.counts.status": "warn"}
        out = self.out()
        code, answer = gate(shop().run_file(**warn), out)
        self.assertEqual(code, 0, answer)
        self.assertEqual(answer["warnings"], ["counts"])
        shop().write("dist/report.json", ARTIFACT[:20])
        try:
            code, answer = gate(shop().run_file(**warn), out)
        finally:
            shop().write("dist/report.json", ARTIFACT)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_output_corrupt")
        self.assertEqual(answer["warnings"], ["counts"])
        self.assertEqual(os.listdir(out), [],
                         "the refused run left the earlier permission behind")


class Artifact(Base):
    def test_an_artifact_that_is_not_on_disk_is_refused(self):
        # B1: the artifact is opened; a run that only says it wrote one is not enough.
        code, answer = gate(shop().run_file(**{"artifact.path": "dist/absent.json"}))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_output_corrupt")

    def test_an_artifact_with_other_bytes_is_refused(self):
        # B1: same length, so only the digest can see it.
        other = ARTIFACT.replace('"rows": 8', '"rows": 9')
        self.assertEqual(len(other), len(ARTIFACT))
        shop().write("dist/other.json", other)
        try:
            code, answer = gate(shop().run_file(**{"artifact.path": "dist/other.json"}))
        finally:
            (shop().repo / "dist" / "other.json").unlink()
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_output_corrupt")

    def test_an_artifact_that_was_not_written_is_refused(self):
        code, answer = gate(shop().run_file(**{"artifact.written": False}))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_output_corrupt")

    def test_an_artifact_that_the_run_calls_incomplete_is_refused(self):
        code, answer = gate(shop().run_file(**{"artifact.complete": False}))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_output_corrupt")

    def test_an_artifact_with_the_right_digest_and_the_wrong_size_is_refused(self):
        code, answer = gate(shop().run_file(**{"artifact.bytes": len(ARTIFACT) + 1}))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_output_corrupt")

    def test_an_artifact_inside_the_gates_own_output_folder_is_refused(self):
        # ruling 8: the gate writes and removes publish.json; it is no artifact.
        out = self.out()
        run = shop().run_file()
        document = json.loads(Path(run).read_text(encoding="utf-8"))
        document["artifact"]["path"] = "publish.json"
        inside = Path(out) / "run.json"
        inside.write_text(json.dumps(document), encoding="utf-8")
        code, answer = gate(inside, out)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_invalid")


class Gates(Base):
    def test_a_gate_result_for_another_artifact_is_refused(self):
        code, answer = gate(shop().run_file(**{"gates.suite.artifact_sha256": "0" * 64}))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_gate_elsewhere")

    def test_a_gate_the_config_names_and_the_run_omits_is_refused(self):
        run = shop().run_file()
        document = json.loads(Path(run).read_text(encoding="utf-8"))
        del document["gates"]["replay"]
        Path(run).write_text(json.dumps(document), encoding="utf-8")
        code, answer = gate(run)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_gate_missing")

    def test_a_failure_in_a_gate_the_config_does_not_name_is_refused(self):
        code, answer = gate(shop().run_file(
            **{"gates.audit": {"status": "fail",
                               "artifact_sha256": ARTIFACT_SHA}}))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_gate_failed")


class Ticket(Base):
    def test_a_closed_ticket_publishes_nothing(self):
        # #12: the closed-ticket route.
        out = self.out()
        run = shop().run_file(**{"ticket.state": "closed"})
        got = cli(*argv_for(run, out))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertEqual(cli_report(got)["code"], "publish_ticket_closed")
        self.assertEqual(os.listdir(out), [])


class PositiveControl(Base):
    def receipt(self, **changes):
        folder = shop().folder("receipt")
        path = folder / "receipt.json"
        document = {"schema": "bvh.publish.receipt/1", "run_id": "run-077",
                    "credential": "PUBLISH_TOKEN", "target": "docs-site",
                    "artifact": {"path": "dist/report.json",
                                 "sha256": ARTIFACT_SHA,
                                 "bytes": len(ARTIFACT)},
                    "read_back": {"sha256": ARTIFACT_SHA,
                                  "bytes": len(ARTIFACT)},
                    "at": "2026-12-19T23:00:00Z"}
        document.update(changes)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def claim(self, **changes):
        keys = {"claim.kind": "cannot_publish",
                "claim.probe": {"attempted": True, "refused": True,
                                "reason": "the deploy right is not held"}}
        keys.update(changes)
        return keys

    def test_a_park_claim_without_a_positive_control_is_refused(self):
        # #13: a probe alone, this run's own permission, and a hand-typed file.
        out = self.out()
        code, answer = gate(shop().run_file(**self.claim()), out)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_claim_unproven")
        code, answer = gate(shop().run_file(), out)
        self.assertEqual(code, 0, answer)
        code, answer = gate(shop().run_file(**self.claim(
            **{"claim.control": {"receipt": str(Path(out, "publish.json"))}})))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_claim_unproven")
        typed = shop().folder("typed") / "typed.json"
        typed.write_text(json.dumps({"schema": "bvh.publish.receipt/1"}),
                         encoding="utf-8")
        code, answer = gate(shop().run_file(
            **self.claim(**{"claim.control": {"receipt": str(typed)}})))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_claim_unproven")

    def test_every_receipt_field_has_its_refusal(self):
        # ruling 3: closed key set, exact types, and a read-back that landed.
        good = json.loads(self.receipt().read_text(encoding="utf-8"))
        claim_run = shop().run_file(**self.claim())
        own_id = json.loads(Path(claim_run).read_text(encoding="utf-8"))["run_id"]
        cases = {"run_id": [None, "", " run-077", 7, []],
                 "credential": [None, "", 7, "OTHER_TOKEN"],
                 "target": [None, "", 7, "production"],
                 "artifact": [None, [], {"path": "x"},
                              {"path": "x", "sha256": "0" * 64, "bytes": 0},
                              {"path": "x", "sha256": ARTIFACT_SHA, "bytes": 1,
                               "extra": 1}],
                 "read_back": [None, [], {"sha256": ARTIFACT_SHA},
                               {"sha256": "1" * 64, "bytes": len(ARTIFACT)},
                               {"sha256": ARTIFACT_SHA, "bytes": 0}],
                 "at": [None, "", "x", "2026-12-19T23:00:00",
                        "2999-01-01T00:00:00Z"]}
        for field, values in cases.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    receipt = self.receipt(**{field: value})
                    code, answer = gate(shop().run_file(**self.claim(
                        **{"claim.control": {"receipt": str(receipt)}})))
                    self.assertEqual(code, 1, (field, value, answer))
                    self.assertEqual(answer["code"], "publish_claim_unproven")
        for field in ("schema", "run_id", "credential", "target", "artifact",
                      "read_back", "at"):
            with self.subTest(missing=field):
                document = dict(good)
                del document[field]
                path = self.receipt()
                path.write_text(json.dumps(document), encoding="utf-8")
                code, answer = gate(shop().run_file(**self.claim(
                    **{"claim.control": {"receipt": str(path)}})))
                self.assertEqual(code, 1, (field, answer))
                self.assertEqual(answer["code"], "publish_claim_unproven")
        path = self.receipt(unexpected="x")
        code, answer = gate(shop().run_file(**self.claim(
            **{"claim.control": {"receipt": str(path)}})))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_claim_unproven")
        # this run's own receipt, under its own id
        receipt = self.receipt(run_id=own_id)
        document = json.loads(Path(claim_run).read_text(encoding="utf-8"))
        document["claim"]["control"] = {"receipt": str(receipt)}
        Path(claim_run).write_text(json.dumps(document), encoding="utf-8")
        code, answer = gate(claim_run)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_claim_unproven")

    def test_a_probe_that_was_not_refused_is_no_claim(self):
        receipt = self.receipt()
        code, answer = gate(shop().run_file(**self.claim(
            **{"claim.probe": {"attempted": True, "refused": False},
               "claim.control": {"receipt": str(receipt)}})))
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_claim_unproven")

    def test_another_runs_receipt_with_the_same_target_is_a_control(self):
        # #13: the positive control shows the publish working somewhere.
        run = shop().run_file(**self.claim(
            **{"claim.control": {"receipt": str(self.receipt())}}))
        got = cli(*argv_for(run, self.out()))
        self.assertEqual(got.returncode, 3, got.stdout + got.stderr)
        answer = cli_report(got)
        self.assertEqual(answer["code"], "publish_parked")
        self.assertIs(answer["publish"], False)


class Scan(Base):
    def test_an_unwired_scan_refuses_the_publish(self):
        # STO-6: the permission passes the outbound scan, or nothing is published.
        unwired = shop().write("scan.unwired.json",
                               json.dumps({"scan": "example-engine/v9",
                                           "fail_closed": True}))
        out = self.out()
        code, answer = gate(shop().run_file(), out, scan=unwired)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_scan_refused")
        self.assertEqual(os.listdir(out), [])
        code, answer = gate(shop().run_file(), out, scan=False)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_scan_refused")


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
                code, answer = gate(shop().run_file(**{key: value}))
                self.assertEqual(code, 1, answer)
                self.assertEqual(answer["code"], "publish_invalid")

    def test_a_deeply_nested_run_is_a_typed_refusal(self):
        # ruling 8: a RecursionError is a fault of reading, not a traceback.
        path = shop().write("deep.json", "[" * 4000 + "]" * 4000)
        try:
            code, answer = gate(path)
        finally:
            path.unlink()
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_invalid")

    def test_an_out_folder_that_is_a_file_is_a_typed_refusal(self):
        out = shop().write("out-is-a-file", "not a folder\n")
        code, answer = gate(shop().run_file(), out)
        self.assertEqual(code, 1, answer)
        self.assertEqual(answer["code"], "publish_invalid")

    def test_a_missing_run_file_is_a_counted_refusal(self):
        # CTL-2 through one reader: a missing input is counted, not a traceback.
        got = cli(*argv_for(shop().repo / "no-such-run.json", self.out()))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = cli_report(got)
        self.assertEqual(answer["code"], "inputs_incomplete")
        self.assertEqual(answer["counts"]["failed"], 1)

    def test_a_relative_rows_path_is_bound_to_the_judged_tree(self):
        """1d: a relative `rows` resolves against the run's tree, never the cwd."""
        import test_counts
        work = Path(self.out())
        work.mkdir(parents=True, exist_ok=True)
        inside = work / "project-rows.jsonl"
        inside.write_text('{"id": "p1", "class": "unit", "result": "pass"}\n',
                          encoding="utf-8", newline="\n")
        outside = work.parent / "elsewhere-rows.jsonl"
        outside.write_text('{"id": "x1", "class": "unit", "result": "pass"}\n',
                           encoding="utf-8", newline="\n")
        run_path = work / "run.json"
        run_path.write_text("{}", encoding="utf-8")

        def record(rows):
            return {"schema": "bvh.counts.record/1",
                    "corpus": {"path": str(test_counts.CORPUS)},
                    "script": {"path": str(test_counts.GOOD)},
                    "rows": rows, "classes": ["unit"],
                    "total": 1, "per_class": {"unit": 1}}

        row = publish_gate._count_checked(record("project-rows.jsonl"),
                                          str(test_counts.CORPUS),
                                          str(run_path))
        self.assertEqual(row["rows"], 1, row)
        with self.assertRaises(publish_gate.Refused) as caught:
            publish_gate._count_checked(record("../elsewhere-rows.jsonl"),
                                        str(test_counts.CORPUS), str(run_path))
        self.assertEqual(caught.exception.code, "publish_count_unchecked")
        self.assertIn("outside the judged tree", caught.exception.detail)

    def test_a_count_is_judged_by_count_rows_on_the_gates_own_path(self):
        """r28: the gate's count check is the module's own counter, field by field.

        The script is right on the corpus and keeps the LAST duplicate's class;
        the project's rows hold a cross-class duplicate, so the script's split is
        wrong where `count_rows` is right — and the gate refuses it, naming the
        count's own code.
        """
        import test_counts
        work = Path(self.out()) if not os.path.isdir(self.out()) else \
            Path(self.out())
        work.mkdir(parents=True, exist_ok=True)
        buggy = work / "buggy.py"
        buggy.write_text(test_counts.JudgedByRows.BUGGY_LAST_CLASS,
                         encoding="utf-8", newline="\n")
        rows = work / "project.jsonl"
        rows.write_text('{"id": "p1", "class": "unit", "result": "pass"}\n'
                        '{"id": "p1", "class": "integration", "result": "pass"}\n',
                        encoding="utf-8", newline="\n")
        count = {"schema": "bvh.counts.record/1",
                 "corpus": {"path": str(test_counts.CORPUS)},
                 "script": {"path": str(buggy)}, "rows": str(rows),
                 "classes": ["unit", "integration"],
                 "total": 1, "per_class": {"integration": 1}}
        with self.assertRaises(publish_gate.Refused) as caught:
            publish_gate._count_checked(count, str(test_counts.CORPUS), None)
        self.assertEqual(caught.exception.code, "publish_count_unchecked")
        self.assertIn("count_mis_total", caught.exception.detail)
        self.assertIn("per_class", caught.exception.detail)

    def test_the_gates_count_path_reads_the_three_shapes_by_the_row_rule(self):
        """r45 (1)-(3): U+2028 is one row, NaN and an invisible id count nothing.

        The reader's three cases through the gate's own count path
        (`publish_gate._count_checked`, which is `counts.check_record`): the
        honest record of a row carrying U+2028 is accepted, and the record the
        broken reader published (`total: 1` for a row of `NaN`, for an id of one
        zero-width space) is refused with the count's own code.
        """
        import test_counts
        work = Path(self.out())
        work.mkdir(parents=True, exist_ok=True)

        def record(text, name, **over):
            rows = work / ("%s.jsonl" % name)
            rows.write_text(text, encoding="utf-8", newline="\n")
            body = {"schema": "bvh.counts.record/1",
                    "corpus": {"path": str(test_counts.CORPUS)},
                    "script": {"path": str(test_counts.GOOD)},
                    "rows": str(rows), "classes": ["unit"],
                    "total": 1, "per_class": {"unit": 1}}
            body.update(over)
            return body

        honest = record('{"id": "p1", "class": "unit", "result": "pass", '
                        '"note": "a\u2028b"}\n', "separator")
        row = publish_gate._count_checked(honest, str(test_counts.CORPUS), None)
        self.assertEqual((row["rows"], row["total"]), (1, 1), row)

        for name, text in (
                ("nan", '{"id": "p1", "class": "unit", "result": "pass", '
                        '"score": NaN}\n'),
                ("invisible", '{"id": "\u200b", "class": "unit", '
                              '"result": "pass"}\n')):
            with self.subTest(case=name):
                count = record(text, name)
                with self.assertRaises(publish_gate.Refused) as caught:
                    publish_gate._count_checked(count, str(test_counts.CORPUS),
                                                None)
                self.assertEqual(caught.exception.code,
                                 "publish_count_unchecked")
                self.assertIn("count_mis_total", caught.exception.detail)

    def test_a_stale_permission_is_removed_by_a_refusal(self):
        # ruling 8: it is removed first, before the work.
        out = self.out()
        code, answer = gate(shop().run_file(), out)
        self.assertEqual(code, 0, answer)
        self.assertTrue(Path(out, "publish.json").is_file())
        code, answer = gate(shop().run_file(**{"ticket.state": "closed"}), out)
        self.assertEqual(code, 1, answer)
        self.assertEqual(os.listdir(out), [])

    def test_a_permission_that_cannot_be_removed_has_its_own_exit(self):
        # ruling 8: a folder where the permission would be cannot be unlinked.
        out = self.out()
        (Path(out) / "publish.json").mkdir()
        code, answer = gate(shop().run_file(), out)
        self.assertEqual(code, 2, answer)
        self.assertEqual(answer["code"], "stale_permission_left")
        self.assertIn("publish.json", answer["permission"])


if __name__ == "__main__":
    unittest.main()
