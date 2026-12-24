"""The A/B SOP gate that runs before the compare (AB-1; plan 4.3 S10, 5.1 rows).

The fixture is the sprint 1 evidence kit `core/tests/ab_acceptance_lib.py`: the
same repository, reports and spec the real `core/sprint_ab.py collect` reads. So
these tests also show that this module reads the spec the compare reads, and
judges nothing the compare does not judge.
"""
import json
import os
import shutil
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


def healthy(stage):
    """The gate's answer for the honest spec, once per stage."""
    if stage not in _HEALTHY:
        _line, spec = honest_spec()
        _HEALTHY[stage] = ab_spec.check(spec, stage=stage)
    return _HEALTHY[stage]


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
    """(line, spec) for one honest sprint with a clean tree, built once.

    The repository and its evidence files are the expensive part; each test gets
    its own deep copy of the spec document, so one fixture answers many questions.
    """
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


def write_spec(spec):
    folder = Path(tempfile.mkdtemp(prefix="ab-spec-", dir=shop().dir))
    path = folder / "spec.json"
    path.write_text(json.dumps(spec, indent=1), encoding="utf-8")
    return path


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
    def _loosen(self, change):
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
                         write_spec(self._loosen({"enabled": False})))
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        self.assertEqual(report(answer)["code"], "ab_policy_disabled")
        for name, change in (("floor", {"noise_floor": {"repeats": 0}}),
                             ("waiver", {"waiver": {"auto": True}}),
                             ("arms", {"arms": 2}),
                             ("tree", {"comparability": {"dirty_tree": "ignore"}})):
            with self.subTest(case=name):
                codes = [code for code, _detail
                         in ab_spec.check_policy(self._loosen(change))]
                self.assertEqual(codes, ["ab_policy_loosened"], change)

    def test_a_tightened_policy_is_accepted(self):
        self.assertEqual(ab_spec.check_policy(
            self._loosen({"arms": 4, "noise_floor": {"repeats": 2},
                          "last_runs": {"window": 3}})), [])

    def test_an_unknown_key_is_refused(self):
        codes = [code for code, _detail
                 in ab_spec.check_policy(self._loosen({"relax": True}))]
        self.assertEqual(codes, ["ab_policy_unknown_key"])


class Comparability(unittest.TestCase):
    def test_a_dirty_tree_is_refused_as_non_comparable(self):
        # #5: the verdict is neither FAIL nor NOT_MEASURED; the run is not comparable.
        line, spec = honest_spec()
        tracked = "pear/tests/test_basket.py"
        lib.git(shop().repo, "checkout", "-f", line.base)
        try:
            self.assertTrue(healthy("before_b").ok,
                            "the bar must pass a clean tree or it refuses everything")
            target = Path(shop().repo) / tracked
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
        answer = run_cli("--spec", str(write_spec(spec)), "--stage", "before_b")
        self.assertEqual(answer.returncode, 1, answer.stdout + answer.stderr)
        got = report(answer)
        self.assertEqual(got["code"], "ab_stale_a")
        self.assertNotIn(got["code"], VERDICTS)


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
        for change in ({"outputs": None},):
            with self.subTest(change=change):
                line = shop().line(**change)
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

    def test_the_answer_carries_no_verdict(self):
        text = json.dumps(healthy("before_compare").as_dict())
        for word in VERDICTS:
            self.assertNotIn(word, text,
                             "the SOP gate judged; the compare is the one judge")


class Shapes(unittest.TestCase):
    def test_a_policy_or_a_spec_of_the_wrong_shape_is_refused_by_name(self):
        for document in ({"arms": "three"}, {"schema": "bvh.ab.policy/9"}):
            with self.subTest(document=document):
                codes = [code for code, _detail
                         in ab_spec.check_policy(document)]
                self.assertEqual(codes, ["ab_policy_shape"])
        answer = ab_spec.check({"repo": {}, "admission": {}, "shared_state": {}},
                               stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["ab_spec_invalid"])

    def test_a_host_file_that_cannot_be_read_is_a_counted_refusal(self):
        # CTL-2 through one reader: an unreadable input is refused, not raised.
        _line, spec = honest_spec()
        gone = Path(shop().dir, "no-such-pulls.json")
        spec["host"]["pull_requests"] = str(gone)
        answer = ab_spec.check(spec, stage="before_b")
        self.assertFalse(answer.ok)
        self.assertEqual(answer.codes(), ["inputs_incomplete"])


class LastRuns(unittest.TestCase):
    def test_last_runs_never_ended_well_is_named_before_the_sprint(self):
        # #27: named before the sprint starts, from reports that exist by then.
        _line, spec = honest_spec()
        good = spec["runs"]["reference"]["report"]
        folder = Path(tempfile.mkdtemp(prefix="ab-last-", dir=shop().dir))
        bad = json.loads(Path(good).read_text(encoding="utf-8"))
        bad["status"] = "incomplete"
        bad_path = folder / "bad.json"
        bad_path.write_text(json.dumps(bad), encoding="utf-8")
        red = json.loads(json.dumps(bad))
        red["status"] = "complete"
        red["tests"] = dict(list(red["tests"].items())[:1], **{"x/tests/test_x.py::X::test_y": "fail"})
        red_path = folder / "red.json"
        red_path.write_text(json.dumps(red), encoding="utf-8")
        got = run_cli("--pre-sprint", "--project", "orchard",
                      "--report", str(good))
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(report(got)["project"], "orchard")
        got = run_cli("--pre-sprint", "--project", "orchard",
                      "--report", str(good), "--report", str(bad_path))
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        answer = report(got)
        self.assertEqual(answer["code"], "ab_last_runs_bad")
        self.assertEqual(answer["project"], "orchard")
        self.assertEqual(answer["named"], ["orchard"])
        for broken in (bad_path, red_path):
            with self.subTest(report=broken.name):
                decision = ab_spec.pre_sprint("orchard", [good, str(broken)])
                self.assertFalse(decision.ok)
                self.assertEqual(decision.codes(), ["ab_last_runs_bad"])
                self.assertEqual(decision.named, ["orchard"])


if __name__ == "__main__":
    unittest.main()
