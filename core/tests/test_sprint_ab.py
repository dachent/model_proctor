#!/usr/bin/env python3
"""What the acceptance file cannot see: the planted check's own honesty, `declare
--write`, and the R5 table as the data the code reads.

Everything else the old file tested is covered, with the real command line, by
`test_ab_acceptance.py` (HonestSprints, Declared, NotCovered, Completeness,
Admission, ManifestAndRecord, PinnedCheck, PlantedAndOutputs, Declare,
TwoSprints, Store and the reported Attempts defect); it was deleted rather than
kept beside it.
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

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent
sys.path.insert(0, str(_CORE))
sys.path.insert(0, str(_HERE))

import ab_acceptance_lib as lib  # noqa: E402
import ab_cli  # noqa: E402
import ab_files  # noqa: E402
import ab_table  # noqa: E402
import sprint_ab  # noqa: E402


def digest(data):
    return hashlib.sha256(data).hexdigest()


_SHOPS = []


def setUpModule():
    _SHOPS.append(lib.Shop())


def tearDownModule():
    while _SHOPS:
        _SHOPS.pop().close()


class Downloaded(unittest.TestCase):
    """72: an artifact unpacked here still names the outputs its report holds.

    In CI the report names the runner's own absolute path
    (`D:/a/repo/repo/evals/replay/out/`). A downloaded artifact holds the same
    folder under its workspace-relative spelling, beside report.json, so
    `collect` must find it there: four files are compared, and a file that is
    not in the artifact is missing.
    """

    PATHS = (lib.R1, lib.R3)

    @classmethod
    def setUpClass(cls):
        cls.shop = _SHOPS[0]

    def scene(self):
        line = self.shop.line(files={lib.SOURCE: "def add():\n    return 2\n"})
        line.pr(11, {lib.SOURCE: "def add():\n    return 3\n"})
        self.shop.flush()
        evidence = lib.Evidence(line)
        for arm in ("a", "r", "b"):
            data = getattr(evidence, arm)["outputs"]
            data.clear()
            for path in self.PATHS:
                data[path] = ("%s\n" % path).encode()
        return evidence

    def downloaded(self, evidence, drop=None):
        """The artifact as it lands: each arm in its own folder, the report
        naming another machine's absolute path (72). The one record beside the
        runs travels with the reference arm's report (S4-O23 H-2)."""
        import shutil
        spec_path = Path(evidence.write())
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        record = ab_files.record_path(spec["shared_state"], spec["runs"])
        travels = (Path(record), Path(str(record) + ".restored"))
        for arm in ("reference", "repeat", "candidate"):
            report_path = Path(spec["runs"][arm]["report"])
            report = json.loads(report_path.read_text(encoding="utf-8"))
            artifact = spec_path.parent / ("artifact-" + arm)
            target = artifact / "evals" / "replay" / "out"
            target.parent.mkdir(parents=True)
            shutil.move(str(Path(report["outputs"])), str(target))
            if drop:
                (target / drop).unlink()
            report["outputs"] = "D:/a/elsewhere/evals/replay/out/"
            written = artifact / "report.json"
            written.write_text(json.dumps(report, indent=1), encoding="utf-8")
            spec["runs"][arm]["report"] = str(written)
            if arm == "reference":
                for one in travels:
                    shutil.copy2(str(one), str(artifact / one.name))
        path = spec_path.with_name("downloaded-spec.json")
        path.write_text(json.dumps(spec), encoding="utf-8")
        return path

    def collect(self, spec):
        record = spec.with_name("downloaded-record.json")
        done = lib.tool("collect", str(spec), "--out", str(record), read=record)
        self.assertEqual(done.exit, 0, done.stdout + done.stderr)
        self.record_path = record
        return done.json

    def test_every_output_of_a_downloaded_artifact_is_compared(self):
        record = self.collect(self.downloaded(self.scene()))
        for arm in ("reference", "candidate"):
            self.assertEqual(sorted(record["facts"]["runs"][arm]["outputs"]),
                             sorted(self.PATHS), arm)
        verdict = self.compare()
        items = verdict.get("items") or {}
        for path in self.PATHS:
            self.assertNotEqual(items.get(path), "missing", path)

    def test_an_output_absent_from_the_artifact_is_missing(self):
        record = self.collect(
            self.downloaded(self.scene(), drop=lib.R3))
        self.assertEqual(
            sorted(record["facts"]["runs"]["candidate"]["outputs"]),
            [path for path in sorted(self.PATHS) if path != lib.R3])
        verdict = self.compare()
        self.assertEqual((verdict.get("items") or {}).get(lib.R3), "missing")

    def compare(self):
        path = self.record_path.with_name("downloaded-verdict.json")
        if path.exists():
            path.unlink()
        done = lib.tool("compare", str(self.record_path), "--json-out", str(path),
                        read=path)
        self.assertIsNotNone(done.json, done.stdout + done.stderr)
        return done.json


class PlantedCheck(unittest.TestCase):
    """The planted check must fail when the comparison cannot see the change."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="s11-plant-test-"))
        self.folder = self.work / "out"
        (self.folder / "replay").mkdir(parents=True)
        self.data = b'{"r1": 1}\n'
        (self.folder / "replay" / "r1.json").write_bytes(self.data)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.work, ignore_errors=True)

    def test_an_honest_arm_is_planted_and_named(self):
        arm = {"folder": str(self.folder),
               "outputs": {"replay/r1.json": digest(self.data)}}
        found, untried = ab_files.plant(arm, ["replay/r1.json"],
                                     self.work / "a", sprint_ab.compare_arms)
        self.assertTrue(found)
        self.assertEqual(untried, [])

    def test_an_arm_whose_comparison_cannot_see_the_change_is_not_checked(self):
        """Red: the check answers `done` without comparing anything."""
        blind = self.data + b"\nplanted\n"
        arm = {"folder": str(self.folder),
               "outputs": {"replay/r1.json": digest(blind)}}
        found, untried = ab_files.plant(arm, ["replay/r1.json"],
                                     self.work / "b", sprint_ab.compare_arms)
        self.assertFalse(found)
        self.assertEqual(untried, ["replay/r1.json"])

    def _two_paths(self):
        (self.folder / "replay" / "r2.json").write_bytes(b'{"r2": 2}\n')
        return ["replay/r1.json", "replay/r2.json"]

    def test_one_of_two_paths_found_and_the_second_missed_is_not_measured(self):
        """AB-1[4]: two paths, one whose planting is found and one the
        comparison is blind to. The check is untried, so the row answers
        NOT_MEASURED (`sprint_ab.py:979-982`), never a green.

        The comparison is the one the seam takes (`plant(..., compare)`): it
        walks the paths it knows -- A's declaration -- and cannot see
        `replay/r2.json` at all.
        """
        paths = self._two_paths()
        arm = {"folder": str(self.folder),
               "outputs": {"replay/r1.json": digest(self.data)}}

        def declared_only(want, got, given):
            # a compare over the manifest it was handed: r2 is outside it
            return sprint_ab.compare_arms(
                want, got, [path for path in given if path in want["outputs"]])

        found, untried = ab_files.plant(arm, paths, self.work / "c",
                                        declared_only)
        self.assertFalse(found, "a check blind to one of two paths passed")
        self.assertEqual(untried, ["replay/r2.json"],
                         "the found path stays tried; the missed one is named")

    def test_a_second_declaration_that_hides_its_plant_is_not_measured(self):
        """The same two paths with the real compare: r2 declares the digest of
        the *planted* bytes, so no pass can see r2's change. The product still
        refuses and names r2."""
        paths = self._two_paths()
        second = (self.folder / "replay" / "r2.json").read_bytes()
        arm = {"folder": str(self.folder),
               "outputs": {"replay/r1.json": digest(self.data),
                           "replay/r2.json": digest(second + b"\nplanted\n")}}
        found, untried = ab_files.plant(arm, paths, self.work / "d",
                                        sprint_ab.compare_arms)
        self.assertFalse(found, "a blind second path passed the planted check")
        self.assertIn("replay/r2.json", untried)


class Rows(unittest.TestCase):
    def test_every_row_of_the_table_is_data_the_code_reads(self):
        """Red: the table and the code drift apart and nobody notices."""
        effects = {row[3] for row in ab_table.R5_TABLE} | \
                  {row[4] for row in ab_table.R5_TABLE}
        self.assertEqual(effects, {"ok", "fail", "not_measured", "FAIL"})
        for row in ab_table.R5_TABLE:
            self.assertEqual(len(row), 5, row)


class DeclareWrites(unittest.TestCase):
    """`declare --write` puts the rows it printed into the file it named."""

    @classmethod
    def setUpClass(cls):
        cls.shop = lib.Shop()

    @classmethod
    def tearDownClass(cls):
        cls.shop.close()

    def test_it_writes_the_file_it_names(self):
        line = self.shop.line()
        step = line.branch(11, {lib.TEXT: '{"label": 2}\n'})
        self.shop.flush()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ab_cli.main(["declare", "--repo", str(self.shop.repo),
                                "--base", line.base, "--head", step, "--pr", "11",
                                "--write"])
        self.assertEqual(code, 0, err.getvalue())
        answer = json.loads(out.getvalue())
        written = Path(self.shop.repo) / answer["path"]
        self.assertTrue(written.is_file())
        self.assertEqual(json.loads(written.read_text(encoding="utf-8")),
                         answer["rows"])
        self.assertIn({"test": lib.TEXT, "kind": "changed"}, answer["rows"])


class Console(unittest.TestCase):
    """The verdict must not depend on what the console can encode.

    A tool that answers PASS and then exits 1 on a file name is wrong. The child
    is started with neither PYTHONUTF8 nor PYTHONIOENCODING (a normal Windows
    pipe), and again with PYTHONIOENCODING=cp1252, which cannot hold Cyrillic.
    """

    @classmethod
    def setUpClass(cls):
        cls.shop = lib.Shop()
        name = "pear/tests/test_\u0441\u0430\u0434.py"
        line = cls.shop.line(files={name: lib.tests("Sad", "test_a")})
        line.pr(11, {name: lib.tests("Sad", "test_a", note="x")})
        cls.shop.flush()
        cls.one = lib.Evidence(line)
        assert cls.one.collect().exit == 0
        cls.running = {
            label: cls.shop.pool.submit(
                cls.run_tool, "compare", cls.one.record, "--json-out",
                cls.one.dir / (label.replace(" ", "-") + ".json"), extra=extra)
            for label, extra in (("neither variable", {}),
                                 ("cp1252", {"PYTHONIOENCODING": "cp1252"}))}

    @classmethod
    def tearDownClass(cls):
        cls.shop.close()

    @staticmethod
    def run_tool(*args, extra=None):
        env = {key: value for key, value in os.environ.items()
               if key not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(extra or {})
        return subprocess.run(
            [sys.executable, "-B", str(_CORE / "sprint_ab.py"),
             *[str(one) for one in args]],
            capture_output=True, env=env, timeout=300)

    def test_a_name_the_console_cannot_encode_does_not_kill_the_command(self):
        """Red: a PASS or a FAIL costs exit 1 and a traceback because of a file name."""
        for label in self.running:
            with self.subTest(label):
                done = self.running[label].result()
                err = done.stderr.decode("utf-8", "replace")
                self.assertNotIn("Traceback", err, err[-600:])
                self.assertEqual(done.returncode, 1, err[-600:])
                self.assertIn(b"FAIL", done.stdout)
                json.loads((self.one.dir / (label.replace(" ", "-") + ".json"))
                           .read_text(encoding="utf-8"))


class Survivors(unittest.TestCase):
    """One test per mutant of the second review: each is red with the mutation in."""

    @classmethod
    def setUpClass(cls):
        cls.shop = lib.Shop()
        cls.ev = {}

        def quiet():
            line = cls.shop.line().pr(11, {lib.SOURCE: "def add():\n    return 2\n"})
            return lib.Evidence(line)

        one = quiet()
        one.runs = [lib.host_run(7001, lib.CI, "success", start=8),
                    lib.host_run(6999, lib.CI, "success", start=9),
                    lib.host_run(8001, lib.PINNED, "success", start=1)]
        cls.ev["m2"] = one
        one = quiet()
        one.pinned["run_attempt"] = 2
        cls.ev["m3"] = one
        one = quiet()
        one.pinned["conclusion"] = "failure"
        cls.ev["m4"] = one
        one = quiet()
        one.set(lib.BASKET + "::Basket.test_weigh", None)
        cls.ev["m10"] = one
        one = quiet()
        one.b["run_id"] = "8001"
        one.pinned["run_attempt"] = 1
        cls.ev["g4"] = one
        root = cls.shop.line().base
        base = cls.shop.commit(dict(cls.shop.trees[root],
                                    **{lib.SOURCE: "def add():\n    return 5\n"}),
                               root, message="base")
        line = lib.Line(cls.shop, base)
        noop = cls.shop.commit(line.tree(), base, root, message="a merge of an ancestor")
        line.head = noop
        line.prs = []
        cls.ev["m11"] = lib.Evidence(line)
        cls.shop.flush()
        cls.running = {name: cls.shop.pool.submit(one.go)
                       for name, one in cls.ev.items()}

    @classmethod
    def tearDownClass(cls):
        cls.shop.close()

    def verdict(self, out):
        return out.verdict, out.reason

    def test_the_first_run_is_the_earliest_by_its_clock_not_by_the_list(self):
        """m2: the list order decides which green run counts."""
        self.assertEqual(self.verdict(self.running["m2"].result()),
                         ("NO OUTPUT CHANGE", "no_output_change_or_none_declared"))

    def test_the_pinned_summary_must_name_the_attempt_the_host_has(self):
        """m3: a summary of another attempt of the same run is believed."""
        out = self.running["m3"].result()
        self.assertEqual(self.verdict(out)[0], "NOT_MEASURED")
        self.assertEqual(self.ev["m3"].compare().reason, "pinned_summary_foreign")

    def test_a_pinned_summary_that_says_failure_is_a_fail(self):
        """m4: the pinned check's own conclusion is not the host's."""
        self.assertEqual(self.verdict(self.running["m4"].result()),
                         ("NOT_MEASURED", "pinned_summary_foreign"))

    def test_a_run_row_never_changes_its_status(self):
        """m8: a stored run row takes another status quietly."""
        line = self.shop.line().pr(11, {lib.SOURCE: "def add():\n    return 3\n"})
        self.shop.flush()
        green = lib.Evidence(line).host(
            lib.host_run(7001, lib.CI, "success"),
            lib.host_run(8001, lib.PINNED, "success", start=1))
        green.b["attempt"] = 1
        lost = lib.Evidence(line).host(
            lib.host_run(7001, lib.CI, "success"),
            lib.host_run(8001, lib.PINNED, "cancelled", start=1))
        lost.b["attempt"] = 1
        database = self.shop.database()
        green.collect()
        first = green.store(database, "V-green")
        self.assertEqual(first.exit, 0, str(first))
        lost.collect()
        second = lost.store(database, "V-lost")
        self.assertEqual((second.exit, second.reason), (2, "run_differs"), str(second))

    def test_a_candidate_that_is_short_of_a_result_is_not_measured(self):
        """m10: the candidate's own counts are not checked."""
        out = self.running["m10"].result()
        self.assertEqual(out.verdict, "NOT_MEASURED")
        self.assertEqual(out.reason, "results_short")

    def test_the_pinned_run_is_never_the_candidate(self):
        """G4: B is the sprint's own test run; the pinned check runs only main's suites."""
        out = self.running["g4"].result()
        self.assertEqual(out.verdict, "NOT_MEASURED")
        self.assertEqual(out.reason, "candidate_is_pinned")

    def test_a_merge_no_pull_request_names_is_unattributed(self):
        """m11: a home-made merge passes for a pull request."""
        out = self.running["m11"].result()
        self.assertEqual(out.verdict, "NOT_MEASURED")
        self.assertEqual(out.reason, "unattributed_commit")


class StartedAt(unittest.TestCase):
    """The arm report's `started_at` is outside everything the verdict reads.

    `scripts/run_report.py` writes it (the earliest moment its suite reports name),
    and `ab_spec` orders last runs by it. A verdict must not depend on it: the same
    spec with the field, without it, and with a time that differs by one byte gives
    the same answer, no `started_at` item, and no change in what is declared. A,
    made by the tools of main, may lack it altogether.
    """

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.shop = lib.Shop()
        line = cls.shop.line()
        line.pr(1, {lib.TEXT: '{"label": 2}\n'})
        cls.shop.flush()
        cls.evidence = lib.Evidence(line)
        cls.spec = json.loads(Path(cls.evidence.write()).read_text(encoding="utf-8"))
        cls.copies = cls.shop.folder("started-at")
        # the one record beside the runs travels with the reports (S4-O23 H-2)
        record = ab_files.record_path(cls.spec["shared_state"], cls.spec["runs"])
        for one in (Path(record), Path(str(record) + ".restored")):
            shutil.copy2(str(one), str(cls.copies / one.name))

    def tearDownClass(cls):
        cls.shop.close()

    tearDownClass = classmethod(tearDownClass)

    def _with(self, arms):
        """The spec whose named arms carry these `started_at` values (or none)."""
        spec = json.loads(json.dumps(self.spec))
        for arm, when in arms.items():
            report = json.loads(Path(spec["runs"][arm]["report"]).read_text(
                encoding="utf-8"))
            path = Path(self.copies) / ("%s-%s.json" % (
                arm, (when or "none").replace(":", "").replace("-", "")))
            if when is None:
                report.pop("started_at", None)
            else:
                report["started_at"] = when
            path.write_text(json.dumps(report), encoding="utf-8")
            spec["runs"][arm]["report"] = str(path)
        return spec

    def _verdict(self, spec):
        out = sprint_ab.compare(sprint_ab.collect(spec))
        return out.verdict, out.reason, dict(out.items), list(out.declared), \
            list(out.undeclared)

    def test_the_verdict_is_the_same_with_and_without_the_field(self):
        bare = self._with({"reference": None, "repeat": None, "candidate": None})
        fielded = self._with({"reference": "2026-12-01T00:00:00Z",
                              "repeat": "2026-12-01T00:00:30Z",
                              "candidate": "2026-12-01T01:00:00Z"})
        other = self._with({"reference": "2026-12-01T00:00:01Z",
                            "repeat": "2026-12-01T00:00:31Z",
                            "candidate": "2026-12-01T01:00:01Z"})
        first = self._verdict(bare)
        self.assertTrue(first[0] in ("PASS", "FAIL"), first)
        self.assertEqual(self._verdict(fielded), first)
        self.assertEqual(self._verdict(fielded), first)
        self.assertEqual(self._verdict(other), first, "a byte-different time moved "
                                                      "the verdict or an item")
        self.assertNotIn("started_at", first[2])

    def test_a_made_by_the_tools_of_main_may_lack_it(self):
        mixed = self._with({"reference": None, "repeat": None,
                            "candidate": "2026-12-01T01:00:00Z"})
        first = self._verdict(self._with({"reference": None, "repeat": None,
                                          "candidate": None}))
        self.assertEqual(self._verdict(mixed), first)


class Brief(unittest.TestCase):
    """AB-1#14: the trusted verdict and the script's own stand in one brief.

    The compare script's reconciliation of declarations is the candidate's own
    work, labelled Detect (AB-1 R17 iii); what *decides* is the trusted part —
    the pinned check on `main`, the host's saved conclusions, the owner's look.
    The brief must carry both, each named, so a reader sees which is which. Red
    without it: a brief whose verdict stands with no pinned or trusted section.
    """

    def record(self):
        return {"sprint": 3,
                "facts": {
                    "git": {"base_sha": "a" * 40, "base_tree_sha": "b" * 40,
                            "head_sha": "c" * 40, "head_tree_sha": "d" * 40},
                    "runs": {"candidate": {"run_id": "run-1", "attempt": 1}},
                    "manifest": {"path": "ab/manifest.json",
                                 "source": "the spec"},
                    "admission": {"main_source": "run-9"},
                    "pinned": {"run_id": "run-9", "run_attempt": 1,
                               "head_sha": "c" * 40, "conclusion": "success",
                               "changed": [], "own": []}},
                "attempts": []}

    def test_the_brief_carries_the_trusted_verdict_beside_the_scripts(self):
        result = sprint_ab.Result(self.record())
        result.verdict, result.reason = "PASS", ""
        brief = ab_cli.render(result)
        self.assertIn("| what decides | the pinned check on main and the owner's "
                      "own look (AB-1 R17 iii)", brief)
        self.assertIn("## Pinned check (its own saved summary)", brief)
        self.assertIn("run `run-9` attempt 1", brief)
        self.assertIn("## What this verdict takes on trust", brief)
        for line in sprint_ab.TRUSTED:
            self.assertIn(line, brief)
        self.assertIn("## Verdict", brief)
        self.assertIn("PASS", brief)
        payload = ab_cli.payload(result)
        self.assertEqual(payload["verdict"], "PASS")
        self.assertEqual(payload["trusted"], list(sprint_ab.TRUSTED))


class PlantedNotTried(unittest.TestCase):
    """AB-1[15]: the planting's own reason, as the verdict's word.

    The planted check is the report's proof that the comparison can see a change:
    each output path the manifest carries is changed in a copy of A and the
    compare must name it. A comparison that sees none of them leaves the check
    untried, and the row answers **NOT_MEASURED** with the check's own reason
    (`sprint_ab.py`: `planted_not_tried`) -- never NO OUTPUT CHANGE, which would
    say "we looked and nothing moved".

    The comparison the seam takes is the plain one (`plant`'s `compare`
    argument); here it is a comparison that sees nothing, so the verdict word
    this part names is exercised by the shipped `sprint_ab.compare`.
    """

    @classmethod
    def setUpClass(cls):
        cls.shop = lib.Shop()
        line = cls.shop.line()
        line.pr(11, {})                     # one merge, no file moved
        cls.shop.flush()
        cls.evidence = lib.Evidence(line)
        cls.spec = json.loads(Path(cls.evidence.write()).read_text(encoding="utf-8"))

    def test_a_comparison_blind_to_every_planted_path_is_not_measured(self):
        from unittest import mock

        real = sprint_ab.compare_arms

        def blind(want, got, given=(), **rest):
            # the planting's own call carries the arm's outputs and nothing else;
            # a comparison blind to the planted bytes names no path
            if isinstance(want, dict) and set(want) == {"outputs"}:
                return {}
            return real(want, got, given, **rest)

        with mock.patch.object(sprint_ab, "compare_arms", blind):
            out = sprint_ab.compare(sprint_ab.collect(self.spec))
        self.assertEqual(out.reason, "planted_not_tried", str(out))
        self.assertEqual(out.verdict, "NOT_MEASURED", str(out))
        self.assertEqual(sorted(out.planted), [],
                         "an untried check named a planted path")
        self.assertFalse(out.planted_checked, str(out.planted_checked))

    def test_one_of_two_planted_paths_missed_is_not_measured(self):
        """AB-1[4] at the verdict (audit-1's hole): the arm carries two output
        paths, the comparison sees the first and is blind to the second.

        The row answers NOT_MEASURED with `planted_not_tried` and names the
        missed path -- never NO OUTPUT CHANGE, and never a pass on the one path
        it did see. The found path stays tried; only the missed one is named.
        """
        from unittest import mock

        real = sprint_ab.compare_arms
        seen_first = {lib.R1}

        def half_blind(want, got, given=(), **rest):
            if isinstance(want, dict) and set(want) == {"outputs"}:
                name = set(real(want, got, given, **rest))
                return {one: None for one in name & seen_first}
            return real(want, got, given, **rest)

        with mock.patch.object(sprint_ab, "compare_arms", half_blind):
            out = sprint_ab.compare(sprint_ab.collect(self.spec))
        self.assertEqual(out.verdict, "NOT_MEASURED", str(out))
        self.assertEqual(out.reason, "planted_not_tried", str(out))
        self.assertFalse(out.planted_checked, str(out.planted_checked))
        self.assertEqual(sorted(out.planted), [lib.R1],
                         "the found path stays tried; the missed one is named")
        self.assertTrue(any(lib.R3 in one for one in out.notes),
                        "the verdict names the path it never tried: %r" % (out.notes,))


if __name__ == "__main__":
    unittest.main()
