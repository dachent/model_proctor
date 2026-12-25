#!/usr/bin/env python3
"""One test per refusal code of the sprint A/B compare, with the real modules.

`core/tests/test_control_codes.py` reads the codes out of the source; each of the
29 tests here drives one of them through the entry point that raises it (the
`collect` command, the git half, the store, or the command line) on a small real
repository made by the acceptance fixture. The rows of `docs/controls/pending.json`
name one of these methods each.
"""
import contextlib
import io
import json
import sqlite3
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent
sys.path.insert(0, str(_CORE))
sys.path.insert(0, str(_HERE))

import ab_acceptance_lib as lib  # noqa: E402
import ab_cli  # noqa: E402
import ab_git  # noqa: E402
import ab_store  # noqa: E402
import ledger as ledger_module  # noqa: E402
import sprint_ab  # noqa: E402

MANIFEST = "docs/ab/manifest.json"
DERIVED = "docs/ab/derived.json"
BASELINE = "docs/baseline/baseline.json"

_SHOP = []
_LINE = []


def setUpModule():
    _SHOP.append(lib.Shop())


def tearDownModule():
    while _SHOP:
        _SHOP.pop().close()
    while _LINE:
        _LINE.pop()


class Base(unittest.TestCase):
    """One small repository for the whole file; every test makes its own line."""

    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.shop = _SHOP[0]

    def flush(self):
        self.shop.flush()

    def quiet(self, **changes):
        """A sprint that changes one source file and nothing the compare looks at."""
        if changes:
            line = self.shop.line(**changes).pr(
                11, {lib.SOURCE: "def add():\n    return 2\n"})
            self.flush()
            return lib.Evidence(line)
        if not _LINE:
            _LINE.append(self.shop.line().pr(
                11, {lib.SOURCE: "def add():\n    return 2\n"}))
            self.flush()
        return lib.Evidence(_LINE[0])

    def refuses(self, code, call, *args, **kwargs):
        with self.assertRaises(ab_git.AbRefused) as found:
            call(*args, **kwargs)
        self.assertEqual(found.exception.code, code, found.exception)
        return found.exception

    def spec(self, evidence, change=None):
        """The spec file of one evidence, optionally altered, as a path."""
        path = Path(evidence.write())
        if change is not None:
            data = json.loads(path.read_text(encoding="utf-8"))
            change(data)
            path = path.with_name("altered-spec.json")
            path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def fact(self, evidence, change):
        """The record's collect refused with this code after `change`."""
        return self.refuses(change[0], sprint_ab.collect,
                            str(self.spec(evidence, change[1])))


class SprintAb(Base):
    """core/sprint_ab.py: the reader and the judge."""

    def test_spec_invalid_a_spec_without_a_repository(self):
        self.refuses("spec_invalid", sprint_ab.collect,
                     {"sprint": "s1", "repo": {}})

    def test_run_incomplete_a_report_without_a_field(self):
        one = self.quiet()

        def change(data):
            data["runs"]["candidate"]["report"] = self.drop(one, "status")

        self.fact(one, ("run_incomplete", change))

    def drop(self, evidence, key):
        path = evidence.dir / "report-candidate.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop(key)
        path = evidence.dir / ("report-" + key + ".json")
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def test_run_invalid_a_report_with_an_unknown_result(self):
        one = self.quiet()
        one.set(lib.BASKET, "maybe")
        self.refuses("run_invalid", sprint_ab.collect, str(one.write()))

    def test_run_elsewhere_a_report_of_another_tree(self):
        one = self.quiet()
        one.b["tree_sha"] = "1" * 40
        self.fact(one, ("run_elsewhere", lambda data: None))

    def test_run_manifest_differs_a_report_of_another_manifest(self):
        one = self.quiet()
        one.b["manifest_sha256"] = "2" * 64
        self.fact(one, ("run_manifest_differs", lambda data: None))

    def test_host_invalid_a_run_file_without_a_list(self):
        one = self.quiet()

        def change(data):
            path = Path(data["host"]["runs"])
            path.write_text(json.dumps({"workflow_runs": "none"}),
                            encoding="utf-8")

        self.fact(one, ("host_invalid", change))

    def test_host_incomplete_a_run_list_that_is_cut_off(self):
        one = self.quiet()
        one.total = 9
        self.fact(one, ("host_incomplete", lambda data: None))

    def test_attempt_data_missing_an_attempt_that_was_not_saved(self):
        one = self.quiet()
        one.lost_files = ["7001-1.json"]
        self.fact(one, ("attempt_data_missing", lambda data: None))

    def test_attempt_disagrees_a_saved_attempt_that_is_not_the_list(self):
        one = self.quiet()

        def change(data):
            path = Path(data["host"]["attempts"]) / "7001-1-jobs.json"
            path.write_text(json.dumps({"total_count": 0, "jobs": []}),
                            encoding="utf-8")
            saved = Path(data["host"]["attempts"]) / "7001-1.json"
            payload = json.loads(saved.read_text(encoding="utf-8"))
            payload["head_sha"] = "d" * 40
            saved.write_text(json.dumps(payload), encoding="utf-8")

        self.fact(one, ("attempt_disagrees", change))

    def test_pinned_summary_missing_no_saved_summary(self):
        one = self.quiet()
        one.pinned = None
        self.fact(one, ("pinned_summary_missing", lambda data: None))

    def test_pinned_summary_invalid_a_summary_that_is_not_there(self):
        one = self.quiet()

        def change(data):
            data["host"]["pinned_summary"] = str(one.dir / "absent.json")

        self.fact(one, ("pinned_summary_invalid", change))

    def test_waiver_invalid_a_waiver_row_without_an_item(self):
        self.refuses("waiver_invalid", sprint_ab._waivers,
                     {"waivers": [{"source_id": "github:comment:1"}]})


class GitHalf(Base):
    """core/ab_git.py: the one reader of the repository."""

    def line(self, **changes):
        """One integration line, no evidence files: the git half needs none."""
        line = self.shop.line(**changes)
        self.flush()
        return line

    def ahead(self, line, **changes):
        """One more commit on the line, so base and head differ."""
        line.head = line.shop.commit({**line.tree(), **changes}, line.head,
                                     message="ahead", baseline=False)
        self.flush()
        return line

    def test_spec_invalid_a_ref_with_a_line_break(self):
        line = self.line()
        self.refuses("spec_invalid", ab_git.facts, self.shop.repo,
                     "base\nhead", line.head, [], main_ref=line.base)

    def test_git_failed_a_folder_that_is_not_a_repository(self):
        line = self.line()
        self.refuses("git_failed", ab_git.facts, self.shop.dir, line.base,
                     line.head, [], main_ref=line.base)

    def test_empty_range_base_and_head_are_one_commit(self):
        line = self.line()
        self.refuses("empty_range", ab_git.facts, self.shop.repo, line.base,
                     line.base, [], main_ref=line.base)

    def test_manifest_missing_no_manifest_at_either_end(self):
        line = self.line(files={MANIFEST: None})
        self.ahead(line)
        self.refuses("manifest_missing", ab_git.facts, self.shop.repo,
                     line.base, line.head, [], main_ref=line.base)

    def test_manifest_invalid_a_manifest_without_a_suite(self):
        line = self.ahead(self.line(suites=[]))
        self.refuses("manifest_invalid", ab_git.facts, self.shop.repo,
                     line.base, line.head, [], main_ref=line.base)

    def test_baseline_missing_a_head_without_one(self):
        line = self.ahead(self.line(), **{BASELINE: None})
        self.refuses("baseline_missing", ab_git.facts, self.shop.repo,
                     line.base, line.head, [], main_ref=line.base)

    def test_baseline_invalid_a_baseline_that_is_not_an_object(self):
        line = self.ahead(self.line(), **{BASELINE: "[]\n"})
        self.refuses("baseline_invalid", ab_git.facts, self.shop.repo,
                     line.base, line.head, [], main_ref=line.base)

    def test_derived_invalid_a_derived_list_that_is_not_json(self):
        line = self.line(files={DERIVED: "not json\n"})
        self.ahead(line)
        self.refuses("derived_invalid", ab_git.facts, self.shop.repo,
                     line.base, line.head, [], main_ref=line.base)

    def test_declaration_invalid_a_row_without_a_test(self):
        line = self.line()
        line.pr(11, {}, [{"kind": "changed"}])
        self.flush()
        self.refuses("declaration_invalid", ab_git.facts, self.shop.repo,
                     line.base, line.head, line.prs, main_ref=line.base)

    def test_pinned_summary_invalid_a_summary_without_its_lists(self):
        self.refuses("pinned_summary_invalid", ab_git.parse_summary,
                     "no fenced list here")


class Store(Base):
    """core/ab_store.py: the one transaction."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.records = {}
        for name, source in (("first", "def add():\n    return 2\n"),
                             ("second", "def add():\n    return 3\n")):
            line = cls.shop.line(files={lib.SOURCE: source})
            line.pr(11, {lib.SOURCE: source + "#\n"})
            cls.shop.flush()
            evidence = lib.Evidence(line)
            cls.records[name] = sprint_ab.collect(
                json.loads(Path(evidence.write()).read_text(encoding="utf-8")))
        # a sprint whose own test is red in B: the compare stops there, before
        # its item table, which is where a waiver's source is read
        line = cls.shop.line(files={lib.SOURCE: "def add():\n    return 4\n"})
        red = lib.Evidence(line.pr(11, {lib.SOURCE: "def add():\n    return 5\n"}))
        red.set(lib.BASKET + "::Basket.test_weigh", "fail")
        cls.shop.flush()
        cls.records["red"] = sprint_ab.collect(
            json.loads(Path(red.write()).read_text(encoding="utf-8")))

    def database(self):
        return self.shop.database()

    def store(self, record, database, verdict_id="V-1", sprint=None):
        store = ledger_module.Ledger.open(database)
        try:
            return ab_store.store(record, store, store.connection(), verdict_id,
                                  sprint=sprint)
        finally:
            store.close()

    # Red: a verdict that stops before the compare's item table -- a red test in
    # B here -- reaches the store carrying a waiver nobody owns, and the store
    # writes it; a Done then reads it as the owner's.
    def test_invalid_waiver_a_waiver_with_no_owner_source_before_any_write(self):
        database = self.database()
        record = json.loads(json.dumps(self.records["red"]))
        with self.assertRaises(sprint_ab.AbRefused) as caught:
            store = ledger_module.Ledger.open(database)
            try:
                ab_store.store(record, store, store.connection(), "V-w",
                               waivers={"pear/tests/test_basket.py::Basket.test_weigh":
                                        "nobody"})
            finally:
                store.close()
        self.assertEqual(caught.exception.code, "invalid_waiver",
                         caught.exception)
        conn = sqlite3.connect(str(database))
        try:
            rows = conn.execute("SELECT COUNT(*) FROM ab_verdicts").fetchone()[0]
            runs = conn.execute("SELECT COUNT(*) FROM ab_runs").fetchone()[0]
            waivers = conn.execute("SELECT COUNT(*) FROM waivers").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((rows, runs, waivers), (0, 0, 0),
                         "a refusal wrote rows")

    def test_invalid_waiver_the_spec_s_own_waiver_is_checked_too(self):
        database = self.database()
        record = json.loads(json.dumps(self.records["first"]))
        record["spec"]["waivers"] = [{"item": "replay/r1.json",
                                      "source_id": "transcript:1"}]
        self.refuses("invalid_waiver", self.store, record, database)

    def test_sprint_missing_a_record_without_a_sprint(self):
        record = dict(self.records["first"], sprint="")
        self.refuses("sprint_missing", self.store, record, self.database())

    def test_verdict_differs_a_used_id_with_another_content(self):
        database = self.database()
        self.store(self.records["first"], database)
        self.refuses("verdict_differs", self.store, self.records["second"],
                     database)

    def test_run_differs_a_used_run_id_with_another_tree(self):
        database = self.database()
        self.store(self.records["first"], database)
        self.refuses("run_differs", self.store, self.records["second"], database,
                     "V-2")

    def test_alias_run_missing_an_alias_of_a_run_that_was_never_stored(self):
        record = json.loads(json.dumps(self.records["first"]))
        record["spec"]["runs"]["reference"]["alias_of"] = "5001#1"
        record["facts"]["runs"]["reference"]["alias_of"] = "5001#1"
        self.refuses("alias_run_missing", self.store, record, self.database())

    def test_lock_held_another_writer_holds_the_store(self):
        database = self.database()
        holder = sqlite3.connect(database, isolation_level=None)
        conn = sqlite3.connect(database, timeout=0.1, isolation_level=None,
                               check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=100")
        try:
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaises(ab_git.AbRefused) as found:
                ab_store.store(self.records["first"],
                               ledger_module.Ledger(conn=conn), conn, "V-1")
        finally:
            holder.close()
            conn.close()
        self.assertEqual(found.exception.code, "lock_held")

    def test_schema_refused_a_connection_that_cannot_begin(self):
        database = self.database()
        conn = sqlite3.connect(database)
        conn.close()
        self.refuses("schema_refused", ab_store.store, self.records["first"],
                     ledger_module.Ledger(conn=conn), conn, "V-1")


class CommandLine(Base):
    """core/ab_cli.py: what the command answers before it compares."""

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ab_cli.main([str(one) for one in args])
        return code, out.getvalue(), err.getvalue()

    def test_store_missing_a_path_that_is_not_a_store(self):
        one = self.quiet()
        code, _out, err = self.run_cli("store", self.spec(one), "--state",
                                       one.dir / "absent.db", "--verdict-id", "V-1")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.strip().splitlines()[-1])["refused"],
                         "store_missing")
        self.assertFalse((one.dir / "absent.db").exists())

    def test_waiver_invalid_a_waiver_argument_without_a_source(self):
        one = self.quiet()
        code, _out, err = self.run_cli("compare", self.spec(one), "--waiver",
                                       "pear/tests/test_basket.py")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.strip().splitlines()[-1])["refused"],
                         "waiver_invalid")


if __name__ == "__main__":
    unittest.main()
