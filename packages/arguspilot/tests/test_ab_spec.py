"""The A/B SOP gate that runs before the compare (AB-1; plan 4.3 S10, 5.1 rows).

The fixture is sprint 1's evidence kit `core/tests/ab_acceptance_lib.py`: the same
repository, reports and spec the real `core/sprint_ab.py collect` reads. So these
tests also show that this module reads the spec the compare reads, and judges
nothing the compare does not judge.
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
CORE = REPO / "core"
POLICY = PKG / "ab_policy.json"
SPEC = PKG / "ab_spec.py"
VERDICTS = ("PASS", "FAIL", "NOT_MEASURED", "NO OUTPUT CHANGE", "INCOMPLETE")


def import_kit():
    for path in (str(CORE), str(CORE / "tests"), str(PKG)):
        if path not in sys.path:
            sys.path.insert(0, path)


import_kit()
import ab_spec  # noqa: E402
import ab_acceptance_lib as lib  # noqa: E402
import sprint_ab  # noqa: E402

_SHOP = None
_HONEST = None
_HEALTHY = {}


def shop():
    global _SHOP
    if _SHOP is None:
        _SHOP = lib.Shop()
    return _SHOP


def tearDownModule():
    global _SHOP, _HONEST
    if _SHOP is not None:
        _SHOP.close()
        _SHOP = None
    _HONEST = None


def honest_spec():
    """(line, spec) for one honest sprint with a clean tree, built once."""
    global _HONEST
    if _HONEST is None:
        line = shop().line()
        line.pr(1, {lib.TEXT: '{"label": 2}\n'})
        shop().flush()
        evidence = lib.Evidence(line)
        spec = json.loads(Path(evidence.write()).read_text(encoding="utf-8"))
        _HONEST = (line, spec)
    line, spec = _HONEST
    return line, json.loads(json.dumps(spec))


def healthy(stage):
    """The gate's answer for the honest spec, once per stage."""
    if stage not in _HEALTHY:
        _line, spec = honest_spec()
        _HEALTHY[stage] = ab_spec.check(spec, stage=stage)
    return _HEALTHY[stage]


def write_json(document, name="spec.json"):
    folder = Path(tempfile.mkdtemp(prefix="ab-spec-", dir=shop().dir))
    path = folder / name
    path.write_text(json.dumps(document, indent=1), encoding="utf-8")
    return path


RUN_REPORT = REPO / "scripts" / "run_report.py"


def shipped_reports():
    """Two arm reports made by `run_report run` and `run_report join`, no field by hand.

    The first run's suite passes, the second run's fails; both are the shipped
    producer's own output, `started_at` included.
    """
    base = Path(tempfile.mkdtemp(prefix="shipped-report-"))
    repo = base / "project"
    repo.mkdir()
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_one.py").write_text(
        "import unittest\n\n\nclass One(unittest.TestCase):\n"
        "    def test_ok(self):\n        pass\n", encoding="utf-8")
    manifest = repo / "m.json"
    manifest.write_text(json.dumps({"schema": "bvh.ab.manifest/1",
                                    "suites": ["tests"],
                                    "outputs": ["r.json"]}), encoding="utf-8")
    outputs = base / "out"
    outputs.mkdir()

    def git(*args):
        done = subprocess.run(["git", "-C", str(repo), "-c",
                               "user.email=agent@example.invalid", "-c",
                               "user.name=agent", *args],
                              capture_output=True, text=True, timeout=120,
                              env=dict(os.environ, GIT_CONFIG_NOSYSTEM="1"))
        if done.returncode != 0:
            raise AssertionError("fixture: git %s: %s" % (args, done.stderr[-300:]))

    def producer(*args, run_id="9"):
        env = dict(os.environ, GITHUB_RUN_ID=run_id, GITHUB_RUN_ATTEMPT="1",
                   PYTHONIOENCODING="utf-8")
        done = subprocess.run([sys.executable, str(RUN_REPORT), *args],
                              cwd=str(repo), capture_output=True, text=True,
                              env=env, timeout=600)
        if done.returncode not in (0, 1):          # 1 is a red suite, whose report is still a report
            raise AssertionError("run_report %s: %s" % (args, done.stdout[-400:]))

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "one")
    arm1 = base / "arm-1.json"
    producer("run", "--suite", "tests", "--out", str(base / "reports" / "tests.json"),
             run_id="9")
    producer("join", "--manifest", str(manifest), "--suites", str(base / "reports"),
             "--outputs", str(outputs), "--run-id", "9", "--attempt", "1",
             "--sha", "HEAD", "--out", str(arm1))
    (tests / "test_one.py").write_text(
        "import unittest\n\n\nclass One(unittest.TestCase):\n"
        "    def test_ok(self):\n        self.assertEqual(1, 2)\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "the suite turns red")
    arm2 = base / "arm-2.json"
    producer("run", "--suite", "tests", "--out", str(base / "reports2" / "tests.json"),
             run_id="10")
    producer("join", "--manifest", str(manifest), "--suites", str(base / "reports2"),
             "--outputs", str(outputs), "--run-id", "10", "--attempt", "1",
             "--sha", "HEAD", "--out", str(arm2))
    return str(arm1), str(arm2)


def run_cli(*args):
    with tempfile.TemporaryDirectory(prefix="ab-spec-out-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(SPEC), *args], cwd=scratch,
                              env=env, capture_output=True, text=True, timeout=300)


def report(completed):
    text = (completed.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError("no JSON report on stdout: %r / %r"
                             % (text[-800:], (completed.stderr or "")[-800:]))


class Policy(unittest.TestCase):
    def _change(self, change):
        loose = json.loads(POLICY.read_text(encoding="utf-8"))
        for key, value in change.items():
            if isinstance(value, dict):
                loose.setdefault(key, {}).update(value)
            else:
                loose[key] = value
        return loose

    def test_the_shipped_policy_is_accepted(self):
        answer = run_cli("--check-policy", str(POLICY))
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assertIs(report(answer)["policy"]["enabled"], True)

    def test_a_config_that_disables_ab_is_refused(self):
        # #7: `enabled: false` through the command line, and a loosened key.
        answer = run_cli("--check-policy",
                         write_json(self._change({"enabled": False})))
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "ab_policy_disabled")
        for name, change in (
                ("floor", {"last_runs": {"window": 0}}),
                ("waiver", {"waiver": {"owner_source": False}}),
                ("tree", {"comparability": {"dirty_tree": "ignore"}}),
                ("status", {"comparability": {"a_status": "any"}})):
            with self.subTest(case=name):
                codes = [code for code, _detail
                         in ab_spec.check_policy(self._change(change))]
                self.assertEqual(codes, ["ab_policy_loosened"], change)

    def test_a_tightened_policy_is_accepted(self):
        self.assertEqual(ab_spec.check_policy(
            self._change({"last_runs": {"window": 3}})), [])

    def test_an_unknown_key_is_refused_at_every_depth(self):
        # B12: a typo must not silently relax a rule, at any level.
        for change in ({"relax": True},
                       {"comparability": {"dirty_trees": "ignore"}},
                       {"waiver": {"automatic": True}},
                       {"last_runs": {"windows": 3}}):
            with self.subTest(change=change):
                codes = [code for code, _detail
                         in ab_spec.check_policy(self._change(change))]
                self.assertEqual(codes, ["ab_policy_unknown_key"], change)

    def test_a_wrong_type_at_any_depth_is_a_shape_refusal(self):
        for change in ({"comparability": "ignore"}, {"last_runs": None},
                       {"last_runs": {"window": "3"}}, {"enabled": "yes"},
                       {"waiver": ["owner_source"]},
                       {"last_runs": {"window": True}}):
            with self.subTest(change=change):
                codes = [code for code, _detail
                         in ab_spec.check_policy(self._change(change))]
                self.assertEqual(codes, ["ab_policy_shape"], change)


class Comparability(unittest.TestCase):
    def test_a_dirty_tree_is_refused_as_non_comparable(self):
        # #5: the answer is neither FAIL nor NOT_MEASURED; nothing was measured.
        line, spec = honest_spec()
        lib.git(shop().repo, "checkout", "-f", line.base)
        try:
            self.assertTrue(healthy("before_b").ok,
                            "the bar must pass a clean tree or it refuses everything")
            target = Path(shop().repo) / "pear/tests/test_basket.py"
            original = target.read_text(encoding="utf-8")
            target.write_text(original + "\n# a local edit\n", encoding="utf-8")
            answer = ab_spec.check(spec, stage="before_b")
        finally:
            lib.git(shop().repo, "checkout", "-f", line.base)
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_not_comparable"])
        self.assertNotIn(answer.detail(), VERDICTS)

    def test_a_stale_a_gives_no_verdict(self):
        # #17: A's tree is not main's tree at admission.
        line, spec = honest_spec()
        spec["admission"] = {"main_ref": line.head}
        answer = run_cli("--spec", str(write_json(spec)), "--stage", "before_b")
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        got = report(answer)
        self.assertEqual(got["code"], "ab_stale_a")
        self.assertNotIn(got["code"], VERDICTS)

    def test_an_a_that_ran_on_another_tree_gives_no_verdict(self):
        # B9: A must have run on the base tree, before B starts.
        _line, spec = honest_spec()
        report_path = Path(spec["runs"]["reference"]["report"])
        document = json.loads(report_path.read_text(encoding="utf-8"))
        document["tree_sha"] = spec["repo"]["head_ref"]
        folder = Path(tempfile.mkdtemp(prefix="ab-elsewhere-", dir=shop().dir))
        elsewhere = folder / "report.json"
        elsewhere.write_text(json.dumps(document), encoding="utf-8")
        spec["runs"]["reference"]["report"] = str(elsewhere)
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_stale_a"])
        self.assertFalse(answer.may_start_b)
        # the compare's own rule says the same thing about the same spec
        refused = self._collect(spec)
        self.assertIn("run_elsewhere", refused)

    def _collect(self, spec):
        try:
            sprint_ab.collect(spec)
        except Exception as exc:                    # noqa: BLE001 - the compare's refusal
            return str(exc)
        return ""

    def test_an_a_that_did_not_end_complete_gives_no_verdict(self):
        # B10: a run that did not end is not an A.
        _line, spec = honest_spec()
        report_path = Path(spec["runs"]["repeat"]["report"])
        document = json.loads(report_path.read_text(encoding="utf-8"))
        document["status"] = "incomplete"
        folder = Path(tempfile.mkdtemp(prefix="ab-incomplete-", dir=shop().dir))
        broken = folder / "report.json"
        broken.write_text(json.dumps(document), encoding="utf-8")
        spec["runs"]["repeat"]["report"] = str(broken)
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_a_not_complete"])
        self.assertFalse(answer.may_start_b)


class SharedState(unittest.TestCase):
    def test_a_failed_restore_stops_b(self):
        # #26: the check is read before B runs, and a failure stops B.
        _line, spec = honest_spec()
        spec["shared_state"] = {"ok": False, "detail": "the database did not restore"}
        del spec["runs"]["candidate"]
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_restore_failed"])
        self.assertTrue(answer.may_start_b is False,
                        "the gate must say B may not start")
        spec["shared_state"] = {"ok": True}
        self.assertTrue(healthy("before_b").ok)


class Preregistration(unittest.TestCase):
    def test_a_verdict_without_a_manifest_is_not_reportable(self):
        # #15: an arm that pre-registers no report, and a manifest that misses a leg.
        _line, spec = honest_spec()
        healthy_answer = healthy("before_compare")
        self.assertTrue(healthy_answer.ok, healthy_answer.detail())
        missing_arm = json.loads(json.dumps(spec))
        del missing_arm["runs"]["repeat"]
        answer = ab_spec.check(missing_arm, stage="before_compare")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_preregistration_missing"])
        line = shop().line(outputs=None)
        line.pr(9, {lib.TEXT: '{"label": 3}\n'})
        shop().flush()
        evidence = lib.Evidence(line)
        broken = json.loads(Path(evidence.write()).read_text(encoding="utf-8"))
        answer = ab_spec.check(broken, stage="before_compare")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_preregistration_missing"])
        self.assertNotIn("PASS", answer.detail())

    def test_the_spec_it_accepts_is_the_one_the_compare_reads(self):
        _line, spec = honest_spec()
        self.assertTrue(healthy("before_compare").ok)
        record = sprint_ab.collect(spec)
        self.assertEqual(record["schema"], "bvh.ab.record/1")

    def test_one_report_named_as_a_and_as_its_repeat_is_refused(self):
        # the notes: A and its repeat are two runs, not one file named twice.
        _line, spec = honest_spec()
        spec["runs"]["repeat"]["report"] = spec["runs"]["reference"]["report"]
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_preregistration_missing"])

    def test_a_copy_of_as_report_under_another_name_is_no_repeat(self):
        # the notes: the same run id and attempt is one run, whatever the file.
        _line, spec = honest_spec()
        source = Path(spec["runs"]["reference"]["report"])
        copy = source.with_name("copy-of-a.json")
        copy.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        spec["runs"]["repeat"]["report"] = str(copy)
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_preregistration_missing"])

    def test_a_candidate_from_another_tree_is_refused(self):
        # ruling 10: before_compare refuses a candidate that ran elsewhere.
        _line, spec = honest_spec()
        report_path = Path(spec["runs"]["candidate"]["report"])
        document = json.loads(report_path.read_text(encoding="utf-8"))
        document["tree_sha"] = spec["repo"]["base_ref"]
        folder = Path(tempfile.mkdtemp(prefix="ab-candidate-", dir=shop().dir))
        elsewhere = folder / "report.json"
        elsewhere.write_text(json.dumps(document), encoding="utf-8")
        spec["runs"]["candidate"]["report"] = str(elsewhere)
        answer = ab_spec.check(spec, stage="before_compare")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_preregistration_missing"])
        self.assertIn("frozen head", answer.detail())

    def test_the_answer_carries_no_verdict(self):
        text = json.dumps(healthy("before_compare").as_dict())
        for word in VERDICTS:
            self.assertNotIn(word, text,
                             "the SOP gate judged; the compare is the one judge")


class Shapes(unittest.TestCase):
    def test_a_spec_of_the_wrong_shape_is_refused_by_name(self):
        # B11: `runs` as a list, `host` as a string, a spec that is not an object.
        for spec in ({"repo": {}, "admission": {}, "shared_state": {}},
                     {"repo": {"path": str(shop().repo)}, "admission": {},
                      "shared_state": {}},
                     {"repo": {"path": str(shop().repo)},
                      "admission": {"main_ref": "HEAD"}, "shared_state": {"ok": True},
                      "runs": []},
                     {"repo": {"path": str(shop().repo)},
                      "admission": {"main_ref": "HEAD"}, "shared_state": {"ok": True},
                      "runs": {}, "host": "no"}):
            with self.subTest(spec=list(spec)):
                answer = ab_spec.check(spec, stage="before_b")
                self.assertFalse(answer.ok)
                self.assertEqual(answer.codes(), ["ab_spec_invalid"])

    def test_a_host_file_that_cannot_be_read_is_a_counted_refusal(self):
        # CTL-2 through one reader: an unreadable input is refused, not raised.
        _line, spec = honest_spec()
        spec["host"]["pull_requests"] = str(Path(shop().dir, "no-such-pulls.json"))
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["inputs_incomplete"])

    def test_a_waiver_without_an_owner_source_is_refused(self):
        # `waiver.owner_source` has its effect: the owner's per-item waiver.
        _line, spec = honest_spec()
        spec["waivers"] = [{"item": "pear/tests/test_label.py::Label::test_print",
                            "source_id": "the lane said so"}]
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_spec_invalid"])
        self.assertIn("owner source", answer.detail())


class LastRuns(unittest.TestCase):
    def _report(self, run_id, status="complete", result="pass", started=None,
                attempt=1):
        """A report shaped as `scripts/run_report.py join` writes one, plus
        `started_at` — the field this gate orders by and the one the shipped
        producer does not write yet (S10-B-q.md)."""
        document = {"run_id": run_id, "attempt": attempt, "sha": "1" * 40,
                    "tree_sha": "2" * 40, "manifest_sha256": "3" * 64,
                    "status": status, "absent": [],
                    "tests": {"pear/tests/test_basket.py::Basket::test_add": result},
                    "outputs": "out-%s/" % run_id}
        if started is not None:
            document["started_at"] = started
        folder = Path(tempfile.mkdtemp(prefix="ab-last-", dir=shop().dir))
        path = folder / ("run-%s-%d.json" % (run_id, attempt))
        path.write_text(json.dumps(document), encoding="utf-8")
        return str(path)

    def test_last_runs_never_ended_well_is_named_before_the_sprint(self):
        # #27: named before the sprint starts, from reports that exist by then.
        good = self._report("8001", started="2026-12-01T00:00:00Z")
        bad = self._report("8002", status="incomplete",
                           started="2026-12-02T00:00:00Z")
        red = self._report("8003", result="fail", started="2026-12-03T00:00:00Z")
        got = run_cli("--pre-sprint", "--project", "orchard", "--report", good)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(report(got)["project"], "orchard")
        got = run_cli("--pre-sprint", "--project", "orchard",
                      "--report", good, "--report", bad)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "ab_last_runs_bad")
        self.assertEqual(answer["named"], ["orchard"])
        for broken in (bad, red):
            decision = ab_spec.pre_sprint("orchard", [good, broken])
            self.assertFalse(decision.ok)
            self.assertEqual(decision.codes(), ["ab_last_runs_bad"])
            self.assertEqual(decision.named, ["orchard"])

    def test_one_good_run_in_the_window_is_enough(self):
        # ruling 6: named only when NONE of the window ended well.
        policy = write_json({"schema": "bvh.ab.policy/1",
                             "last_runs": {"window": 3}})
        good_old = self._report("8401", started="2026-12-01T00:00:00Z")
        bad_mid = self._report("8402", status="incomplete",
                               started="2026-12-02T00:00:00Z")
        good_new = self._report("8403", started="2026-12-03T00:00:00Z")
        decision = ab_spec.pre_sprint("orchard", [good_old, bad_mid, good_new],
                                      str(policy))
        self.assertTrue(decision.ok, decision.detail())
        all_bad = [bad_mid,
                   self._report("8404", result="fail",
                                started="2026-12-04T00:00:00Z"),
                   self._report("8405", status="failed",
                                started="2026-12-05T00:00:00Z")]
        decision = ab_spec.pre_sprint("orchard", all_bad, str(policy))
        self.assertFalse(decision.ok)
        self.assertEqual(decision.codes(), ["ab_last_runs_bad"])

    def test_a_report_that_cannot_be_read_is_a_named_project(self):
        # B11: a missing or empty report is a run that did not end well, never a crash.
        good = self._report("8101", started="2026-12-01T00:00:00Z")
        folder = Path(tempfile.mkdtemp(prefix="ab-last-", dir=shop().dir))
        empty = folder / "empty.json"
        empty.write_text("", encoding="utf-8")
        for broken in (str(folder / "absent.json"), str(empty)):
            with self.subTest(broken=Path(broken).name):
                decision = ab_spec.pre_sprint("orchard", [good, broken])
                self.assertFalse(decision.ok)
                self.assertEqual(decision.codes(), ["ab_last_runs_bad"])
                self.assertEqual(decision.named, ["orchard"])

    def test_a_report_without_a_start_time_is_named(self):
        # ruling 7: the shipped producer writes no started_at yet, so a run that
        # cannot be placed is named rather than counted as a good history.
        honest = self._report("8501")
        decision = ab_spec.pre_sprint("orchard", [honest])
        self.assertFalse(decision.ok)
        self.assertEqual(decision.codes(), ["ab_last_runs_bad"])
        self.assertIn("started_at", decision.detail())

    def test_a_window_shorter_than_asked_is_named_as_short(self):
        # B13: fewer distinct runs than the window is not evidence either way.
        good = self._report("8201", started="2026-12-01T00:00:00Z")
        policy = write_json({"schema": "bvh.ab.policy/1",
                             "last_runs": {"window": 3}})
        decision = ab_spec.pre_sprint("orchard", [good], str(policy))
        self.assertFalse(decision.ok)
        self.assertEqual(decision.codes(), ["ab_last_runs_short"])
        self.assertEqual(decision.named, ["orchard"])

    def test_one_run_given_three_times_fills_no_window(self):
        # ruling 7: the same run id and attempt counts once.
        policy = write_json({"schema": "bvh.ab.policy/1",
                             "last_runs": {"window": 3}})
        copies = [self._report("8601", started="2026-12-01T00:00:00Z")
                  for _ in range(3)]
        decision = ab_spec.pre_sprint("orchard", copies, str(policy))
        self.assertFalse(decision.ok)
        self.assertEqual(decision.codes(), ["ab_last_runs_short"])

    def test_the_window_is_ordered_by_each_runs_own_moment(self):
        # ruling 7: moments in UTC, not text. 23:30-05:00 is 04:30Z, later than
        # 01:00Z — a text sort would call it older and pass a bad newest run.
        good = self._report("8302", started="2026-12-02T01:00:00Z")
        late_bad = self._report("8301", status="incomplete",
                                started="2026-12-01T23:30:00-05:00")
        decision = ab_spec.pre_sprint("orchard", [good, late_bad])
        self.assertFalse(decision.ok,
                         "23:30-05:00 is the newer run, and it is bad")
        earlier_bad = self._report("8303", status="incomplete",
                                   started="2026-12-01T20:00:00Z")
        decision = ab_spec.pre_sprint("orchard", [good, earlier_bad])
        self.assertTrue(decision.ok, decision.detail())

    def test_a_failed_run_of_the_same_second_is_never_hidden(self):
        # PR 195's red: the start is in whole seconds, and on a fast runner a good
        # and a failed run tie; the argument's order must not decide.
        good = self._report("8701", started="2026-12-01T00:00:00Z")
        bad = self._report("8702", result="fail",
                           started="2026-12-01T00:00:00Z")
        for paths in ([good, bad], [bad, good]):
            decision = ab_spec.pre_sprint("orchard", paths)
            self.assertFalse(decision.ok)
            self.assertEqual(decision.codes(), ["ab_last_runs_bad"])

    def test_the_reports_the_shipped_producer_writes_are_ordered_by_their_start(self):
        # ruling of review 2 (Q1): a report made by `run_report`, no field by hand.
        first, second = shipped_reports()
        for path in (first, second):
            document = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertRegex(document["started_at"],
                             r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertLessEqual(
            json.loads(Path(first).read_text(encoding="utf-8"))["started_at"],
            json.loads(Path(second).read_text(encoding="utf-8"))["started_at"])
        decision = ab_spec.pre_sprint("orchard", [first])
        self.assertTrue(decision.ok, decision.detail())
        decision = ab_spec.pre_sprint("orchard", [first, second])
        self.assertFalse(decision.ok, "the newer run failed, so the project is named")
        self.assertEqual(decision.codes(), ["ab_last_runs_bad"])
        self.assertEqual(decision.named, ["orchard"])


if __name__ == "__main__":
    unittest.main()
