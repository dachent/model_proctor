"""S3-O24: the four merge controls the outside reader broke, each red first.

  * MRG-1: an earlier run of the same head that calls itself success while one
    of the required jobs failed is a red this head carried;
  * MRG-2: the manifest's Python must name at least major.minor;
  * MRG-4: the drift reads the stated count (`required: 0 (rule 1)` is a zero,
    `disabled` is a zero, anything unreadable is unknown), and an onboarded ref
    missing from the reading is a finding;
  * MRG-5: "into main" is `refs.is_main` everywhere, and a scene with no
    `ab_verdict` is refused rather than read as a PASS.

Every case runs the shipped entry point (the CLI the control's registry row
names) and, where the rule also runs on the governor's path, that path too.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT, import_package

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot" / "bar"))
sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot" / "gov"))
import interfaces as ifc  # noqa: E402
import bar_evaluator as evaluator  # noqa: E402
import drift as drift_module  # noqa: E402
import manifest as manifest_module  # noqa: E402
import suite  # noqa: E402

PYTHON = sys.executable


def child_env():
    """This process's environment without the two PYTHON names."""
    env = {key: value for key, value in __import__("os").environ.items()
           if key.upper() not in ("PYTHONPATH", "PYTHONHOME")}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run(*argv, cwd=None):
    return subprocess.run([PYTHON, *argv], capture_output=True, text=True,
                          timeout=300, cwd=str(cwd or REPO_ROOT),
                          env=child_env())


def document(done):
    try:
        return json.loads(done.stdout or "{}")
    except ValueError:
        return {"raw": done.stdout, "err": done.stderr}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="o24-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp,
                                                            ignore_errors=True))

    def scene(self, **over):
        body = suite.clean(name="the reviewer's scene")
        body.update(over)
        return body

    def write(self, name, body):
        path = self.tmp / name
        path.write_text(json.dumps(body), encoding="utf-8")
        return path


class EarlierRuns(Base):
    """MRG-1 through the control's own entry point and the evaluator."""

    def cli(self, scene):
        path = self.write("scene.json", scene)
        return run(str(PKG / "bar" / "bar_evaluator.py"), "check", "--scene",
                str(path))

    def green(self, **over):
        return self.scene(run={"status": "success",
                               "jobs": ["suites:success", "registry:success"],
                               "started_at": "2026-12-24T10:00:00Z"},
                          approvals=["owner-acct", "gov-bot"], **over)

    def test_a_failed_required_job_in_an_earlier_success_run_is_red(self):
        done = self.cli(self.green(runs=[{
            "status": "success", "jobs": ["suites:failure", "registry:success"],
            "started_at": "2026-12-24T09:00:00Z"}]))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("run_earlier_red", document(done)["codes"])

    def test_a_missing_job_in_an_earlier_run_is_not_red(self):
        """A workflow may not run a job on every push: absence states nothing."""
        done = self.cli(self.green(runs=[{
            "status": "success", "jobs": ["suites:success"],
            "started_at": "2026-12-24T09:00:00Z"}]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(document(done)["codes"], [])

    def test_an_earlier_green_job_is_not_red(self):
        done = self.cli(self.green(runs=[{
            "status": "success",
            "jobs": ["suites:success", "registry:success"],
            "started_at": "2026-12-24T09:00:00Z"}]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_the_governor_path_reads_the_same_runs(self):
        """The hook calls this function with the host's own run list."""
        read, bar = self._read(runs=[{
            "run_id": "r-1", "status": "success",
            "jobs": ["suites:failure", "registry:success"],
            "started_at": "2026-12-24T09:00:00Z"}])
        one = evaluator.evaluate(read, bar)
        self.assertIn("run_earlier_red", one.codes, one.text())

    def _read(self, **over):
        """(read, bar) from the suite's own scene, as `decision.read_all` gives it."""
        import decision
        scene = self.green(**over)
        host = suite.SceneHost(scene)
        read, bar, _unread, _stock = decision.read_all(host, host.number,
                                                       suite.stores_for(scene, host),
                                                       cfg={"contains": None})
        return read, bar


class PythonVersion(Base):
    """MRG-2: at least major.minor, through the shipped prepush."""

    def prepush(self, version):
        import inventory
        tree = self.tmp / ("tree-" + version.replace(".", "_"))
        (tree / ".bvh").mkdir(parents=True)
        (tree / ".bvh" / "prepush.json").write_text(json.dumps({
            "schema": inventory.SCHEMA, "python": version,
            "workflows": {"CI": [".github/workflows/ci.yml"]},
            "jobs": [{"job": "CI", "name": "suites", "cost_s": 8,
                      "command": ["python", "-c", "pass"]}]}),
            encoding="utf-8")
        (tree / "docs" / "ab").mkdir(parents=True)
        (tree / "docs" / "ab" / "manifest.json").write_text(json.dumps({
            "schema": "bvh.ab.manifest/1", "suites": ["tests"],
            "workflows": ["CI"], "test_steps": {"CI": "suites"}}),
            encoding="utf-8")
        (tree / ".github" / "workflows").mkdir(parents=True)
        (tree / ".github" / "workflows" / "ci.yml").write_text(
            suite.workflow_text("CI", ("suites",)), encoding="utf-8")
        (tree / "paths.json").write_text("[]", encoding="utf-8")
        (tree / "README.md").write_text("x\n", encoding="utf-8")
        return run(str(PKG / "bar/manifest.py"), "prepush", "--root", str(tree),
                   "--run", "--paths", str(tree / "paths.json"), cwd=tree)

    def test_a_major_only_version_is_refused(self):
        done = self.prepush("3")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("environment_failure", done.stdout)

    def test_major_minor_is_enough(self):
        self.assertIsNone(manifest_module.python_ok(_One("3.10"),
                                                    running="3.10.4"))
        self.assertIsNone(manifest_module.python_ok(_One("3.10.4"),
                                                    running="3.10.4"))

    def test_another_minor_is_refused(self):
        one = manifest_module.python_ok(_One("3.10"), running="3.14.0")
        self.assertIsNotNone(one)
        self.assertEqual(one.code, "environment_failure")


class _One(object):
    def __init__(self, python):
        self.python = python


class SkipWords(Base):
    """r34 (1): the documented skip directives, whole, through the shipped bar.

    GitHub Actions' list ([skip ci], [ci skip], [no ci], [skip actions],
    [actions skip], a skip-checks: true line), Bitbucket Pipelines' two and Azure
    Pipelines' ***NO_CI*** are all refusals; the one the bar knew nothing of was
    `[actions skip]`.
    """

    def cli(self, scene):
        path = self.write("scene.json", scene)
        return run(str(PKG / "bar" / "bar_evaluator.py"), "check", "--scene",
                   str(path))

    def green(self, **over):
        return self.scene(run={"status": "success",
                               "jobs": ["suites:success", "registry:success"],
                               "started_at": "2026-12-24T10:00:00Z"},
                          approvals=["owner-acct", "gov-bot"], **over)

    DIRECTIVES = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]",
                  "[actions skip]", "skip-checks: true", "***NO_CI***")

    def test_every_documented_directive_is_a_skip(self):
        for text in self.DIRECTIVES:
            with self.subTest(directive=text):
                done = self.cli(self.green(commit_message="urgent %s" % text))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("skip_ci", document(done)["codes"])
                body = self.cli(self.green(pr_body="see below\n%s" % text))
                self.assertEqual(body.returncode, 1, body.stdout + body.stderr)
                self.assertIn("skip_ci", document(body)["codes"])

    def test_a_message_with_no_directive_is_clean(self):
        done = self.cli(self.green(commit_message="a plain message"))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(document(done)["codes"], [])

    def test_the_governor_path_reads_actions_skip(self):
        """The hook evaluates the same read: [actions skip] is a skip there too."""
        import decision
        scene = self.green(commit_message="urgent patch [actions skip]")
        host = suite.SceneHost(scene)
        read, bar, _unread, _stock = decision.read_all(
            host, host.number, suite.stores_for(scene, host),
            cfg={"contains": None})
        one = evaluator.evaluate(read, bar)
        self.assertIn("skip_ci", one.codes, one.text())


class DocumentedWords(Base):
    """r43 (1): every commit-message word the platforms document, one text each.

    The cases are read from `bar_evaluator.COMMIT_WORDS` -- the table the
    markers are built from -- so a documented word cannot be missing from the
    bar and a word the table does not name is not tested here.
    """

    def cli(self, scene):
        path = self.write("scene.json", scene)
        return run(str(PKG / "bar" / "bar_evaluator.py"), "check", "--scene",
                   str(path))

    def green(self, **over):
        return self.scene(run={"status": "success",
                               "jobs": ["suites:success", "registry:success"],
                               "started_at": "2026-12-24T10:00:00Z"},
                          approvals=["owner-acct", "gov-bot"], **over)

    def test_every_acting_word_refuses_and_every_link_word_does_not(self):
        """r44: refused is what ACTS. A link word (`see #206`) changes nothing
        on an issue and is ordinary work; a word that changes its state is the
        smart commit the bar refuses."""
        acting, linking = [], []
        for action, platform, word, example, acts in evaluator.COMMIT_WORDS:
            if acts:
                acting.append((action, platform, word, example))
            else:
                linking.append((action, platform, word, example))
        self.assertTrue(acting and linking, (len(acting), len(linking)))
        for action, platform, word, example in acting:
            with self.subTest(platform=platform, word=word, acts=True):
                done = self.cli(self.green(commit_message=example))
                self.assertEqual(done.returncode, 1,
                                 (action, word, done.stdout, done.stderr))
                self.assertIn("smart_commit", document(done)["codes"],
                              (action, word))
        for action, platform, word, example in linking:
            with self.subTest(platform=platform, word=word, acts=False):
                done = self.cli(self.green(commit_message=example))
                self.assertEqual(done.returncode, 0,
                                 (action, word, done.stdout, done.stderr))
                self.assertNotIn("smart_commit", document(done)["codes"],
                                 (action, word))

    def test_a_bare_reference_in_a_pull_request_text_is_not_refused(self):
        """r44: `see #206` in the body or the title is work, not a smart commit."""
        for text in ("see #206", "addresses #206", "references #206",
                     "ref #206", "refs #206", "re #206"):
            with self.subTest(text=text):
                done = self.cli(self.green(pr_body=text))
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertNotIn("smart_commit", document(done)["codes"])

    def test_the_table_names_every_action_the_page_documents(self):
        actions = {one[0] for one in evaluator.COMMIT_WORDS
                   if one[1] == "bitbucket"}
        self.assertEqual(actions, {"resolve an issue", "reopen an issue",
                                   "mark an issue on hold",
                                   "mark an issue wontfix",
                                   "mark an issue invalid",
                                   "link to a changeset for the issue"})
        # the page's own examples that carry a noun before the number
        words = {one[2] for one in evaluator.COMMIT_WORDS}
        for word in ("reopen", "hold", "wontfix", "invalidate", "see"):
            self.assertIn(word, words)
        # r44: only the link action's words do not act
        for action, platform, word, _example, acts in evaluator.COMMIT_WORDS:
            self.assertEqual(acts,
                             action != "link to a changeset for the issue",
                             (action, platform, word))

    def test_a_colon_without_a_space_is_the_same_keyword(self):
        for text in ("fixes:#12", "closes:#12", "resolve:#12",
                     "wontfix:#12", "reopen:#746", "hold:#123",
                     "invalidates:#45", "closes:bug #12"):
            with self.subTest(text=text):
                done = self.cli(self.green(commit_message=text))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("smart_commit", document(done)["codes"])

    def test_a_lower_case_jira_key_refuses_too(self):
        """Jira's smart-commit page does not state that a lower-case key is
        processed; refusing one costs a rewording, so it refuses."""
        for text in ("proj-12 #resolve", "proj_a-12 #comment fixed"):
            with self.subTest(text=text):
                done = self.cli(self.green(commit_message=text))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("smart_commit", document(done)["codes"])

    def test_an_ordinary_sentence_is_still_clean(self):
        done = self.cli(self.green(commit_message="this prefix #12 is a sentence"))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class SmartKey(Base):
    """r39 (1): a project key is spelled once, in project_config.KEY_PATTERNS."""

    def cli(self, scene):
        path = self.write("scene.json", scene)
        return run(str(PKG / "bar" / "bar_evaluator.py"), "check", "--scene",
                   str(path))

    def green(self, **over):
        return self.scene(run={"status": "success",
                               "jobs": ["suites:success", "registry:success"],
                               "started_at": "2026-12-24T10:00:00Z"},
                          approvals=["owner-acct", "gov-bot"], **over)

    def test_an_underscore_key_is_a_smart_commit(self):
        for text in ("PROJ_A-12 #resolve", "PROJ_A-12 #comment fixed",
                     "PROJA-12 #resolve",
                     # r40: Jira's key length is the administrator's, so the
                     # marker must be at least as wide: 11, 40 and 200 characters
                     "ABCDEFGHIJK-1 #close",
                     "P" * 40 + "-1 #close",
                     "P" * 200 + "-1 #close"):
            with self.subTest(message=text[:30]):
                done = self.cli(self.green(commit_message=text))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("smart_commit", document(done)["codes"])

    def test_every_word_the_expressions_name_refuses(self):
        """r42 (2): one text per word the two markers name, through the check."""
        cases = (("smart_commit", "PROJ_A-1 #comment fixed"),
                 ("smart_commit", "PROJ_A-1 #time 1h"),
                 ("smart_commit", "PROJ_A-1 #resolve"),
                 ("smart_commit", "PROJ-1 #blocked"),
                 ("done_marker", "closing this #done now"),
                 ("done_marker", "closing this #close now"),
                 ("done_marker", "closing this #wontfix now"))
        for code, text in cases:
            with self.subTest(code=code, text=text):
                done = self.cli(self.green(commit_message=text))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(code, document(done)["codes"])

    def test_the_marker_reads_the_one_key_pattern(self):
        import project_config
        patterns = [one.pattern for name, one, _o in evaluator.MARKERS
                    if name == "smart_commit"]
        self.assertTrue([one for one in patterns
                         if project_config.KEY_PATTERNS["jira"] in one],
                        patterns)
        self.assertFalse([one for one in patterns if r"[A-Z0-9]+-\d+" in one],
                         "a second key pattern is spelled in the marker")
        self.assertFalse([one for one in patterns if r"{0,9}" in one
                          or r"{1,10}" in one],
                         "the marker carries a length the platform does not")

    def test_the_governor_path_reads_the_same_message(self):
        import decision
        scene = self.green(commit_message="PROJ_A-12 #resolve")
        host = suite.SceneHost(scene)
        read, bar, _unread, _stock = decision.read_all(
            host, host.number, suite.stores_for(scene, host),
            cfg={"contains": None})
        one = evaluator.evaluate(read, bar)
        self.assertIn("smart_commit", one.codes, one.text())


class TheStateTable(EarlierRuns):
    """r34 (1): one table of job states, each with its class.

    Every state is good, bad or unfinished -- so no state is without a class --
    and `canceled` and `cancelled` are both bad; the failed set is that table's
    bad class, not a second list.
    """

    def test_every_state_has_one_class(self):
        table = evaluator.JOB_STATES
        self.assertTrue(table)
        for name, kind in table.items():
            self.assertIn(kind, ("good", "bad", "unfinished"), name)
        for kind in ("good", "bad", "unfinished"):
            self.assertTrue([name for name, one in table.items() if one == kind],
                            kind)

    def test_the_failed_set_is_the_bad_class(self):
        self.assertEqual(
            sorted(evaluator.FAILED_STATES),
            sorted(name for name, kind in evaluator.JOB_STATES.items()
                   if kind == "bad"))
        self.assertIn("canceled", evaluator.FAILED_STATES)
        self.assertIn("cancelled", evaluator.FAILED_STATES)

    def test_a_canceled_earlier_job_is_red_through_the_bar(self):
        done = self.cli(self.green(runs=[{
            "status": "success",
            "jobs": ["suites:canceled", "registry:success"],
            "started_at": "2026-12-24T09:00:00Z"}]))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("run_earlier_red", document(done)["codes"])


class StatedCount(Base):
    """MRG-4: the count the value states; unknown is never clean; a missing ref."""

    def settings(self, **over):
        body = {"now": 1000.0,
                "expected": {"main": {"required_checks": ["present",
                                                          "required: 2"]}},
                "refs": {"main": [["required_checks", "present",
                                   "required: 2"]]}}
        body.update(over)
        return body

    def cli(self, body):
        path = self.write("settings.json", body)
        return run(str(PKG / "bar/drift.py"), "drift", "--settings", str(path))

    def test_a_zero_with_another_digit_in_the_text_is_a_drift(self):
        done = self.cli(self.settings(refs={"main": [
            ["required_checks", "present", "required: 0 (rule 1)"]]}))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("setting_changed", document(done).get("reasons", [{}])[0].get("code", ""))

    def test_a_disabled_rule_is_a_count_of_zero(self):
        done = self.cli(self.settings(refs={"main": [
            ["required_checks", "present", "disabled"]]}))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("setting_changed", document(done).get("reasons", [{}])[0].get("code", ""))

    def test_a_value_that_cannot_be_read_is_unknown_never_clean(self):
        done = self.cli(self.settings(refs={"main": [
            ["required_checks", "present", "as the plugin says"]]}))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("setting_unknown", document(done).get("reasons", [{}])[0].get("code", ""))

    def test_an_onboarded_ref_missing_from_the_reading_is_a_finding(self):
        done = self.cli(self.settings(
            expected={"main": {"required_checks": ["present", "required: 2"]},
                      "release/1": {"required_checks": ["present", "required: 2"]}}))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("setting_absent", document(done).get("reasons", [{}])[0].get("code", ""))
        self.assertIn("release/1", done.stdout)

    def test_a_changed_word_beside_an_equal_count_is_still_a_drift(self):
        """The count is read first; the rest of the value is compared as before."""
        done = self.cli(self.settings(
            expected={"main": {"required_checks": ["present",
                                                   "strict: True; required: 1"]}},
            refs={"main": [["required_checks", "present",
                            "strict: False; required: 1"]]}))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("setting_changed", document(done).get("reasons", [{}])[0]
                      .get("code", ""))

    def test_a_state_only_present_setting_states_a_positive_count(self):
        """r34 (2): with only `present` onboarded, the value still has to state a
        positive count -- the real host's "required: None", a zero and a disabled
        or bypassed rule never read as present-and-clean."""
        for value, code in (("required: None", "setting_unknown"),
                            ("0 required", "setting_changed"),
                            ("disabled (bypass enabled)", "setting_unknown"),
                            ("bypass enabled", "setting_unknown")):
            with self.subTest(value=value):
                done = self.cli(self.settings(
                    expected={"main": {"required_approvals": "present"}},
                    refs={"main": [["required_approvals", "present", value]]}))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(code,
                              [one["code"]
                               for one in document(done)["reasons"]])
        # the twin: a positive count is clean, and a state setting stays prose
        clean = self.cli(self.settings(
            expected={"main": {"required_approvals": "present",
                               "no_direct_push": "present"}},
            refs={"main": [["required_approvals", "present", "required: 2"],
                           ["no_direct_push", "present", "owner only"]]}))
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)

    def test_the_governor_path_reads_the_same_state_only_values(self):
        for value, code in (("required: None", "setting_unknown"),
                            ("0 required", "setting_changed"),
                            ("disabled (bypass enabled)", "setting_unknown")):
            with self.subTest(value=value):
                reader = drift_module.Reader(
                    read=lambda ref, value=value: [
                        ifc.SettingView("required_approvals", "present", value)],
                    expected={"main": {"required_approvals": "present"}})
                one = reader.tick(now=1000.0, refs=("main",))
                self.assertIn(code, one.codes, (value, one.as_dict()))

    def test_the_same_words_and_count_are_clean(self):
        done = self.cli(self.settings(
            expected={"main": {"required_checks": ["present",
                                                   "strict: True; required: 1"]}},
            refs={"main": [["required_checks", "present",
                            "strict: True; required: 1"]]}))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_the_governor_path_reads_the_same_texts(self):
        """The hook's drift is this Reader: the same two facts, same answers."""
        for value, code in (("required: 0 (rule 1)", "setting_changed"),
                            ("disabled", "setting_changed"),
                            ("as the plugin says", "setting_unknown")):
            with self.subTest(value=value):
                reader = drift_module.Reader(
                    read=lambda ref, value=value: [
                        ifc.SettingView("required_checks", "present", value)],
                    expected={"main": {"required_checks": ["present",
                                                           "required: 2"]}})
                one = reader.tick(now=1000.0, refs=("main",))
                self.assertIn(code, one.codes, (value, one.as_dict()))

    def test_the_governor_path_sees_a_changed_word_beside_an_equal_count(self):
        reader = drift_module.Reader(
            read=lambda ref: [ifc.SettingView(
                "required_checks", "present", "strict: False; required: 1")],
            expected={"main": {"required_checks": ["present",
                                                   "strict: True; required: 1"]}})
        one = reader.tick(now=1000.0, refs=("main",))
        self.assertIn("setting_changed", one.codes, one.as_dict())


class EarlierRunStates(unittest.TestCase):
    """r18: in an earlier run only a **failed** job is red, through the hook.

    The latest run is unchanged: it must carry every required job as `success`.
    An earlier run of the same head that calls itself success states nothing
    about a job it names as `skipped`, `neutral` or `stale` — a conditional job,
    a `needs:`-skipped dependency, a `continue-on-error` step — so a normal PR
    is not refused for one.
    """

    def setUp(self):
        import test_bar_b
        self.bar_b = test_bar_b
        self.bed = test_bar_b.bed()
        self.addCleanup(self.bed._tidy)

    def answer(self, earlier_jobs, latest_jobs=None):
        import interfaces as ifc
        self.bed.receipt("tree-head")
        host = self.bar_b.host_for(jobs=latest_jobs or self.bar_b.REAL_JOBS)
        head = self.bar_b.HEAD
        host.runs[head] = tuple([
            ifc.RunView("r1", head, "success",
                        jobs=tuple(latest_jobs or self.bar_b.REAL_JOBS),
                        started_at="2026-12-24T10:00:00Z"),
            ifc.RunView("r0", head, "success", jobs=tuple(earlier_jobs),
                        started_at="2026-12-24T09:00:00Z")])
        report = self.bed.hook(host).tick()
        return [one for one in report["prs"] if one["number"] == 1][0]

    def test_a_skipped_job_in_an_earlier_run_is_not_red(self):
        one = self.answer(("suites:skipped", "registry:success"))
        self.assertNotIn("run_earlier_red", one["codes"], one)
        self.assertTrue(one["approved"], one)

    def test_a_neutral_job_in_an_earlier_run_is_not_red(self):
        one = self.answer(("suites:neutral", "registry:success"))
        self.assertNotIn("run_earlier_red", one["codes"], one)
        self.assertTrue(one["approved"], one)

    def test_a_stale_or_unknown_job_in_an_earlier_run_is_not_red(self):
        for state in ("stale", "", "unknown", "<<none>>", "in_progress"):
            with self.subTest(state=state):
                one = self.answer(("suites:%s" % state, "registry:success")
                                  if state else ("suites", "registry:success"))
                self.assertNotIn("run_earlier_red", one["codes"], (state, one))

    def test_a_failed_job_in_an_earlier_run_is_still_red(self):
        for state in ("failure", "error", "timed_out", "cancelled",
                      "action_required", "startup_failure"):
            with self.subTest(state=state):
                one = self.answer(("suites:%s" % state, "registry:success"))
                self.assertIn("run_earlier_red", one["codes"], (state, one))
                self.assertFalse(one["approved"], one)

    def test_the_latest_run_is_unchanged(self):
        """Only `success` in the latest run: `skipped` there is still red."""
        one = self.answer(("suites:success", "registry:success"),
                          latest_jobs=("suites:skipped", "registry:success"))
        self.assertIn("job_not_success", one["codes"], one)
        self.assertFalse(one["approved"], one)


class IntoMain(Base):
    """MRG-5: one reading of main, and no verdict means no pass."""

    def cli(self, scene):
        path = self.write("scene.json", scene)
        return run(str(PKG / "bar/admission.py"), "check", "--scene", str(path))

    def scene(self, **over):
        body = suite.clean(name="an admission without its pass",
                           base_ref="main")
        body.update({"head_ref": "integration/s2", "merge_sha": "head",
                     "ab_verdict": "FAIL"})
        body.update(over)
        return body

    def test_a_spelled_ref_is_the_admission(self):
        for spelling in ("refs/heads/main", "origin/main"):
            with self.subTest(base=spelling):
                done = self.cli(self.scene(base_ref=spelling))
                self.assertEqual(done.returncode, 1,
                                 done.stdout + done.stderr)
                self.assertIn("verdict_failed", document(done)["codes"])

    def test_no_verdict_is_refused_not_a_pass(self):
        scene = self.scene()
        scene.pop("ab_verdict")
        done = self.cli(scene)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("ab_verdict_missing", document(done)["codes"])

    def test_an_unknown_base_is_refused_never_a_step_pr(self):
        """r34 (3): one declared name after one known prefix, letter for letter.

        `MAIN` is not `main`; `refs/remotes/upstream/main` names no declared
        remote; `origin/origin/main` carries the prefix twice. Each is an unknown
        base, refused by name -- not a step PR that may pass.
        """
        for spelling in ("MAIN", "refs/heads/MAIN", "refs/remotes/upstream/main",
                         "origin/origin/main", "refs/remotes/origin",
                         "integration/other"):
            with self.subTest(base=spelling):
                done = self.cli(self.scene(base_ref=spelling))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("ref_unknown", document(done)["codes"])

    def test_a_call_name_is_never_a_remote(self):
        """r36 (2): names, remotes and call are keyword-only after `ref`.

        A third positional argument once passed the call's own name into
        `remotes`, declaring a remote literally called `bar_hook`; a bare string
        as `remotes` would be read letter by letter. Both refuse now.
        """
        import refs
        self.assertEqual(refs.declared("refs/heads/main", names=("main",)),
                         "main")
        with self.assertRaises(TypeError):
            refs.declared("main", ("main",))            # positional `names`
        with self.assertRaises(Exception) as caught:
            refs.declared("main", names=("main",), remotes="bar_hook")
        self.assertEqual(getattr(caught.exception, "code", None),
                         ifc.ARGUMENT_MISSING)
        with self.assertRaises(Exception) as caught:
            refs.declared("bar_hook/main", names=("main",))
        self.assertEqual(getattr(caught.exception, "code", None), "ref_unknown")
        # a remote that is declared does strip, and only once
        self.assertEqual(refs.declared("upstream/main", names=("main",),
                                       remotes=["upstream"]), "main")

    def test_a_config_base_outside_the_judged_set_is_refused_by_name(self):
        """r36 (2)/(3): the bar judges `main` and `integration/...`, and says so.

        `bar_hook/main` is here because the call's own name was once passed as
        the remotes argument: a config base of that spelling, or a remote called
        `bar_hook`, is refused at the door and never reaches a PR's judgment.
        """
        import bar_hook
        for base in ("release/1", "develop", "bar_hook/main"):
            with self.subTest(base=base):
                body = {"bases": [base], "refs": [base],
                        "account": "acc-gov"}
                with self.assertRaises(Exception) as caught:
                    bar_hook.build({"bar": body}, host=object())
                self.assertEqual(getattr(caught.exception, "code", None),
                                 "base_unknown", str(caught.exception))
                self.assertIn("named limit", str(caught.exception))

    def test_the_governor_path_refuses_an_unknown_base(self):
        import bar_hook

        class Pr(object):
            number = 1
            base_ref = "refs/heads/main"

        hook = bar_hook.Hook(host=None, account="acct-gov")
        self.assertTrue(hook._expect_tree(Pr()))
        Pr.base_ref = "MAIN"
        self.assertFalse(hook._expect_tree(Pr()))
        Pr.base_ref = "refs/tags/v1"
        self.assertFalse(hook._expect_tree(Pr()))
        # the declared sprint branch is a declared name, so it is a step PR
        hook.registered_branch = "integration/s2"

        class Step(object):
            number = 2
            base_ref = "integration/s2"

        self.assertFalse(hook._expect_tree(Step()))
