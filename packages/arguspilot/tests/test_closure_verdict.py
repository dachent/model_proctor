#!/usr/bin/env python3
"""Is this sprint's A/B verdict usable? (AB-1, and the lead's correction of F4.)

The verdicts here are recorded through the real writer (`Ledger.record_verdict`
on real `ab_runs` rows), so a reader that agrees with the writer is shown on the
writer's own rows; the cases the writer refuses (a verdict with no manifest, an
undeclared change inside a PASS) are written directly, which is exactly the store
an altered or a hand-built row would be.

What is proved, and by which test:

  * `Pass.test_a_pass_verdict_closes` — the ordinary way: reportable, usable,
    the manifest both arms ran, every item with its result.
  * `NoChange.test_a_no_output_change_verdict_closes` — F4: it is a pass.
  * `Manifest.test_a_verdict_without_a_manifest_hash_is_not_reportable` — and its
    clean twin, the same verdict with the manifest its run ran.
  * `Fail.*` — a FAIL closes with the owner's waiver for exactly each item that
    is not the same; one waiver does not cover another item; no waiver refuses.
  * `NotMeasured.*` — the same rule for a NOT_MEASURED verdict.
  * `Incomplete.test_incomplete_cannot_be_waived` — a waiver on every item still
    refuses: a waiver covers an item, never the run.
  * `Items.*` — a changed item inside a PASS needs its declaration (or its waiver);
    a FAIL whose every item is the same explains nothing.
  * `Waiver.test_a_waiver_without_an_owner_source_covers_nothing`.
  * `Latest.*` — the sprint's last verdict is the one read, and another sprint's
    is not.
  * `Cli.*` — the same answers through the shipped entry point.
  * `Ordinary.test_the_normal_way` — record, then read, with the real store.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import atexit
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for path in (ROOT / "core", ROOT / "packages" / "arguspilot"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import closure_verdict  # noqa: E402
import contract_suite  # noqa: E402
import ledger as ledger_mod  # noqa: E402

NOW = "2026-12-24T09:00:00"
SPRINT = "s2"
A_TREE = "a" * 40
B_TREE = "b" * 40
MANIFEST = "m" * 64
#: Two owner sources in the form the authority register accepts (N4).
OWNER_A = "jira:comment:4711"
OWNER_B = "github:comment:90210"
_SEEDED = {}


def run_in(cwd, script, *args):
    """The shipped module with no stand-in: default environment, this cwd."""
    return subprocess.run(
        [sys.executable,
         str(ROOT / "packages" / "arguspilot" / script), *args],
        cwd=str(cwd), capture_output=True, text=True, timeout=180)


def seeded_store():
    if "path" not in _SEEDED:
        directory = Path(tempfile.mkdtemp(prefix="bvh-verdict-tpl-"))
        _SEEDED["directory"] = directory
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "control.db"
        bootstrap = ledger_mod.Ledger.create(path, at=NOW)
        try:
            contract_suite.seed(bootstrap)
        finally:
            bootstrap.close()
        _SEEDED["path"] = path
    return _SEEDED["path"]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="bvh-verdict-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "control.db"
        shutil.copyfile(seeded_store(), self.path)
        self.ledger = ledger_mod.Ledger.open(self.path)
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()

    # -- fixtures ---------------------------------------------------------
    def runs(self, verdict="PASS", manifest=MANIFEST):
        """The runs a verdict needs, recorded through the writer."""
        self.ledger.record_ab_run(self.conn, "RUN-A", "A", A_TREE, manifest,
                                  sprint=SPRINT, status="complete", at=NOW)
        self.ledger.record_ab_run(self.conn, "RUN-B", "B", B_TREE, manifest,
                                  sprint=SPRINT, status="complete", at=NOW)
        if verdict in ("PASS", "NO OUTPUT CHANGE"):
            self.ledger.record_ab_run(self.conn, "RUN-A2", "A", A_TREE,
                                      manifest, sprint=SPRINT, status="complete",
                                      at=NOW)

    def record(self, verdict="PASS", paths=("pkg/a.py",), items=None,
               declared=(), waivers=(), manifest=MANIFEST, **overrides):
        items = [("I-%d" % number, path, result)
                 for number, (path, result) in enumerate(
                     items if items is not None
                     else [(path, "same") for path in paths], 1)]
        self.runs(verdict, manifest)
        repeated = verdict in ("PASS", "NO OUTPUT CHANGE")
        values = dict(verdict_id="V-1", sprint=SPRINT, a_run="RUN-A",
                      a_tree_sha=A_TREE, verdict=verdict,
                      compared_paths=paths, b_run="RUN-B", b_tree_sha=B_TREE,
                      a_repeat_run="RUN-A2" if repeated else None,
                      planted_checked=1, declared_changes=declared,
                      items=items, waivers=waivers, at=NOW)
        values.update(overrides)
        self.ledger.record_verdict(self.conn, **values)
        return "V-1" if "verdict_id" not in overrides else overrides["verdict_id"]

    def insert_verdict(self, verdict, manifest=MANIFEST, items=None,
                       declared=(), b_run=True, repeat=None, compared=None,
                       declared_raw=None, verdict_id="V-X"):
        """A verdict row built by hand, for the rows the writer refuses.

        `ab_items` and `ab_verdicts` rows are final once written, so a case that
        needs a shape the writer would not record writes it directly — which is
        exactly the altered or hand-built store the reader must not trust.
        """
        if repeat is None:
            repeat = verdict in ("PASS", "NO OUTPUT CHANGE")
        items = items if items is not None else (("pkg/a.py", "changed"),)
        for row_id, arm, tree, spec in (
                ("RUN-A", "A", A_TREE, manifest),
                ("RUN-B", "B", B_TREE, manifest if b_run else None),
                ("RUN-A2", "A", A_TREE, manifest if repeat else None)):
            if spec is None:
                continue
            self.conn.execute(
                "INSERT INTO ab_runs(id, arm, sprint, attempt_no, tree_sha, "
                "manifest_hash, started_at, status) VALUES(?, ?, ?, 1, ?, ?, ?, "
                "'complete')", (row_id, arm, SPRINT, tree, spec, NOW))
        if compared is None:
            compared = [path for path, _result in items]
        self.conn.execute(
            "INSERT INTO ab_verdicts(id, sprint, a_run, a_repeat_run, b_run, "
            "a_tree_sha, b_tree_sha, attempt_no, verdict, planted_checked, "
            "compared_paths, declared_changes, created_at) "
            "VALUES(?, ?, 'RUN-A', ?, ?, ?, ?, 1, ?, 1, ?, ?, ?)",
            (verdict_id, SPRINT, "RUN-A2" if repeat else None,
             "RUN-B" if b_run else None, A_TREE, B_TREE if b_run else None,
             verdict, json.dumps(list(compared)),
             declared_raw if declared_raw is not None
             else (json.dumps(list(declared)) if declared else None), NOW))
        for number, (path, result) in enumerate(items, 1):
            self.conn.execute(
                "INSERT INTO ab_items(id, verdict_id, path, result) "
                "VALUES(?, ?, ?, ?)",
                ("%s-I%d" % (verdict_id, number), verdict_id, path, result))
        return verdict_id

    def insert_waiver(self, verdict_id, item, source=OWNER_A, waiver_id=None):
        self.conn.execute(
            "INSERT INTO waivers(id, verdict_id, item, owner_source_id, text, "
            "created_at, transferable) VALUES(?, ?, ?, ?, 'the owner waived "
            "it', ?, 0)",
            (waiver_id or "W-%s-%s" % (verdict_id, item), verdict_id, item,
             source, NOW))

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(closure_verdict.VerdictRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class Pass(Base):
    def test_a_pass_verdict_closes(self):
        verdict_id = self.record()
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertTrue(answer.usable)
        self.assertTrue(answer.reportable)
        self.assertEqual(answer.manifest, MANIFEST)
        self.assertEqual(answer.verdict, "PASS")
        self.assertEqual(answer.items[0].path, "pkg/a.py")
        self.assertEqual(answer.items[0].result, "same")
        self.assertEqual(answer.counts, {"found": 1, "read": 1, "failed": 0})
        self.assertEqual(answer.codes, [])

    def test_a_pass_with_a_declared_change_closes(self):
        verdict_id = self.record(
            paths=("pkg/a.py", "pkg/b.py"),
            items=[("pkg/a.py", "same"), ("pkg/b.py", "changed")],
            declared=("pkg/b.py",))
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertTrue(answer.usable, answer.codes)
        self.assertTrue(answer.items[1].declared)


class NoChange(Base):
    def test_a_no_output_change_verdict_closes(self):
        verdict_id = self.record(verdict="NO OUTPUT CHANGE",
                                 paths=("pkg/a.py", "pkg/b.py"))
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertTrue(answer.usable, answer.codes)
        self.assertTrue(answer.reportable)
        self.assertEqual(answer.verdict, "NO OUTPUT CHANGE")


class Manifest(Base):
    def test_a_verdict_without_a_manifest_hash_is_not_reportable(self):
        self.insert_verdict("NOT_MEASURED", manifest="",
                            items=(("pkg/a.py", "not_measured"),), b_run=False,
                            repeat=False)
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.reportable)
        self.assertFalse(answer.usable)
        self.assertIsNone(answer.manifest)
        self.assertIn("manifest_missing", answer.codes)

    def test_its_clean_twin_with_the_manifest_reports(self):
        self.insert_verdict("NOT_MEASURED",
                            items=(("pkg/a.py", "not_measured"),), b_run=False,
                            repeat=False)
        self.insert_waiver("V-X", "pkg/a.py")
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertTrue(answer.reportable)
        self.assertEqual(answer.manifest, MANIFEST)
        self.assertTrue(answer.usable, answer.codes)

    def test_two_arms_with_two_manifests_are_not_comparable(self):
        self.runs("NOT_MEASURED")
        self.ledger.record_ab_run(self.conn, "RUN-B2", "B", B_TREE, "n" * 64,
                                  sprint=SPRINT, status="complete", at=NOW)
        self.ledger.record_verdict(
            self.conn, verdict_id="V-2", sprint=SPRINT, a_run="RUN-A",
            a_tree_sha=A_TREE, verdict="NOT_MEASURED",
            compared_paths=("pkg/a.py",), b_run="RUN-B2", b_tree_sha=B_TREE,
            items=[("I-1", "pkg/a.py", "not_measured")],
            waivers=[("pkg/a.py", OWNER_A, "the owner waived it")], at=NOW)
        answer = closure_verdict.assess(self.conn, "V-2")
        self.assertFalse(answer.reportable)
        self.assertIn("manifest_missing", answer.codes)


class Fail(Base):
    def test_a_fail_without_a_waiver_is_refused(self):
        verdict_id = self.record(
            verdict="FAIL", items=[("pkg/a.py", "changed")])
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertFalse(answer.usable)
        self.assertIn("item_unwaived", answer.codes)

    def test_a_fail_with_the_owner_s_waiver_closes(self):
        verdict_id = self.record(
            verdict="FAIL", items=[("pkg/a.py", "changed")],
            waivers=[("pkg/a.py", OWNER_A, "recorded as acceptable")])
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertTrue(answer.usable, answer.codes)
        self.assertEqual(answer.items[0].waiver, OWNER_A)

    def test_one_waiver_does_not_cover_a_second_item(self):
        verdict_id = self.record(
            verdict="FAIL",
            paths=("pkg/a.py", "pkg/b.py"),
            items=[("pkg/a.py", "changed"), ("pkg/b.py", "changed")],
            waivers=[("pkg/a.py", OWNER_A, "acceptable")])
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertFalse(answer.usable)
        self.assertEqual(answer.codes, ["item_unwaived"])
        self.assertIn("pkg/b.py", answer.reasons[0][1])


class NotMeasured(Base):
    def test_a_not_measured_item_needs_its_own_waiver(self):
        verdict_id = self.record(
            verdict="NOT_MEASURED",
            items=[("pkg/a.py", "not_measured")])
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertFalse(answer.usable)
        self.assertEqual(answer.codes, ["item_unwaived"])

    def test_a_waived_not_measured_item_closes(self):
        verdict_id = self.record(
            verdict="NOT_MEASURED", items=[("pkg/a.py", "not_measured")],
            waivers=[("pkg/a.py", OWNER_B, "the owner accepts the gap")])
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertTrue(answer.usable, answer.codes)


class Incomplete(Base):
    def test_incomplete_cannot_be_waived(self):
        verdict_id = self.record(
            verdict="INCOMPLETE", items=[("pkg/a.py", "changed")],
            waivers=[("pkg/a.py", OWNER_A, "the owner waived it")])
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertFalse(answer.usable)
        self.assertEqual(answer.codes, ["incomplete_is_no_verdict"])
        self.assertIn("no waiver reaches it", answer.reasons[0][1])

    def test_an_incomplete_verdict_with_no_items_is_still_never_usable(self):
        self.insert_verdict("INCOMPLETE", items=(), repeat=False)
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertIn("incomplete_is_no_verdict", answer.codes)


class Items(Base):
    def test_a_changed_item_without_a_declaration_refuses_a_pass(self):
        self.insert_verdict("PASS")
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertEqual(answer.codes, ["item_undeclared_change"])

    def test_a_changed_item_inside_a_no_output_change_is_refused(self):
        self.insert_verdict("NO OUTPUT CHANGE", items=(("pkg/a.py", "added"),))
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertEqual(answer.codes, ["item_undeclared_change"])

    def test_a_declared_change_inside_a_pass_closes(self):
        self.insert_verdict("PASS", declared=("pkg/a.py",))
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertTrue(answer.usable, answer.codes)
        self.assertTrue(answer.items[0].declared)

    def test_a_waived_changed_item_closes_a_pass(self):
        self.insert_verdict("PASS")
        self.insert_waiver("V-X", "pkg/a.py")
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertTrue(answer.usable, answer.codes)

    def test_a_fail_whose_items_are_all_the_same_explains_nothing(self):
        verdict_id = self.record(verdict="FAIL")
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertFalse(answer.usable)
        self.assertIn("items_all_same", answer.codes)

    def test_a_verdict_with_no_items_proves_nothing(self):
        self.insert_verdict("FAIL", items=(), repeat=False)
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertIn("items_missing", answer.codes)

    def test_a_compared_path_with_no_item_is_items_missing(self):
        self.insert_verdict("PASS", items=(("pkg/a.py", "same"),),
                            compared=("pkg/a.py", "pkg/b.py"))
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertEqual(answer.codes, ["items_missing"])
        self.assertIn("pkg/b.py", answer.reasons[0][1])

    def test_an_item_for_a_path_not_compared_is_counted_failed(self):
        self.insert_verdict("PASS", items=(("pkg/a.py", "same"),
                                          ("pkg/elsewhere.py", "same")),
                            compared=("pkg/a.py",))
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertEqual(answer.counts, {"found": 2, "read": 1, "failed": 1})
        self.assertIn("item_not_compared", answer.codes)


class Waiver(Base):
    def test_a_waiver_without_an_owner_source_covers_nothing(self):
        self.insert_verdict("FAIL", items=(("pkg/a.py", "changed"),),
                            repeat=False)
        self.insert_waiver("V-X", "pkg/a.py", source="  ")
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertIn("waiver_not_owner", answer.codes)


class Latest(Base):
    def test_the_last_verdict_of_the_sprint_is_the_one_read(self):
        self.record(verdict="FAIL", items=[("pkg/a.py", "changed")])
        self.ledger.record_verdict(
            self.conn, verdict_id="V-2", sprint=SPRINT, a_run="RUN-A",
            a_tree_sha=A_TREE, verdict="FAIL", compared_paths=("pkg/a.py",),
            b_run="RUN-B", b_tree_sha=B_TREE,
            items=[("I-9", "pkg/a.py", "changed")],
            waivers=[("pkg/a.py", OWNER_A, "acceptable")],
            at="2026-12-24T10:00:00")
        answer = closure_verdict.assess_sprint(self.conn, SPRINT)
        self.assertEqual(answer.verdict_id, "V-2")
        self.assertTrue(answer.usable, answer.codes)

    def test_another_sprint_s_verdict_is_not_read(self):
        self.record()
        self.assertRefused("verdict_missing", closure_verdict.assess_sprint,
                           self.conn, "s3")

    def test_an_unknown_verdict_id_is_a_refusal(self):
        self.assertRefused("verdict_missing", closure_verdict.assess, self.conn,
                           "V-404")


class Cli(Base):
    def run_verdict(self, *args):
        from _support import run_module
        return run_module("closure_verdict.py", "--db", str(self.path), *args)

    def test_the_cli_says_usable_for_a_pass(self):
        self.record()
        done = self.run_verdict("--sprint", SPRINT)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertTrue(body["usable"])
        self.assertEqual(body["manifest"], MANIFEST)

    def test_the_cli_says_not_usable_for_an_unwaived_fail(self):
        self.record(verdict="FAIL", items=[("pkg/a.py", "changed")])
        done = self.run_verdict("--sprint", SPRINT)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertFalse(body["usable"])
        self.assertEqual([one["code"] for one in body["reasons"]],
                         ["item_unwaived"])

    def test_the_cli_refuses_a_sprint_with_no_verdict(self):
        done = self.run_verdict("--sprint", "s9")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], "verdict_missing")

    def test_the_cli_refuses_a_store_that_is_not_a_database(self):
        broken = self.dir / "broken.db"
        broken.write_text("not a control.db", encoding="utf-8")
        from _support import run_module
        done = run_module("closure_verdict.py", "--db", str(broken),
                          "--sprint", SPRINT)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)


class Ordinary(Base):
    """The normal way, with the real store: a recorded PASS, then its answer."""

    def test_the_normal_way(self):
        self.record(paths=("pkg/a.py", "pkg/b.py"),
                    items=[("pkg/a.py", "same"), ("pkg/b.py", "changed")],
                    declared=("pkg/b.py",))
        answer = closure_verdict.assess_sprint(self.conn, SPRINT)
        self.assertTrue(answer.reportable)
        self.assertTrue(answer.usable)
        self.assertEqual(len(answer.items), 2)
        self.assertEqual(answer.counts, {"found": 2, "read": 2, "failed": 0})


if __name__ == "__main__":
    unittest.main()


class Shapes(Base):
    """Every wrong shape is one typed refusal, never a traceback."""

    def test_a_string_is_not_a_list_of_items(self):
        usable, reasons = closure_verdict.judge("PASS", "pkg/a.py", {}, [])
        self.assertFalse(usable)
        self.assertEqual([code for code, _detail in reasons], ["items_missing"])
        self.assertIn("list of (path, result) pairs", reasons[0][1])

    def test_a_number_is_not_a_waiver_mapping(self):
        usable, reasons = closure_verdict.judge("FAIL", [("pkg/a.py", "changed")],
                                               7, [])
        self.assertFalse(usable)
        self.assertEqual([code for code, _detail in reasons],
                         ["waiver_not_owner"])

    def test_a_number_is_not_a_verdict_id(self):
        self.assertRefused("verdict_missing", closure_verdict.assess, self.conn,
                           5)


class Relative(Base):
    """The shipped entry point with a relative path and nothing injected."""

    def test_the_cli_reads_a_relative_path(self):
        self.record()
        done = run_in(self.dir, "closure_verdict.py", "--db", "control.db",
                      "--sprint", SPRINT)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertTrue(body["usable"])
        self.assertEqual(body["manifest"], MANIFEST)


class Twice(Base):
    def test_the_same_question_twice_gives_the_same_answer(self):
        self.record(verdict="FAIL", items=[("pkg/a.py", "changed")])
        first = closure_verdict.assess_sprint(self.conn, SPRINT)
        second = closure_verdict.assess_sprint(self.conn, SPRINT)
        self.assertEqual(first.as_dict(), second.as_dict())


class IncompleteItems(Base):
    """A compared path with no item is not measured, and needs its own waiver (B3)."""

    def insert_partial(self, verdict, waiver_items=()):
        self.insert_verdict(verdict, items=(("pkg/a.py", "changed"),),
                            compared=("pkg/a.py", "pkg/b.py", "pkg/c.py"),
                            repeat=False)
        for path in waiver_items:
            self.insert_waiver("V-X", path)
        return "V-X"

    def test_a_fail_whose_compared_path_has_no_item_names_it(self):
        verdict_id = self.insert_partial("FAIL", waiver_items=("pkg/a.py",))
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertFalse(answer.usable)
        self.assertEqual(answer.codes, ["item_unwaived", "item_unwaived"])
        named = " ".join(detail for _code, detail in answer.reasons)
        self.assertIn("pkg/b.py", named)
        self.assertIn("pkg/c.py", named)

    def test_every_compared_path_waived_closes(self):
        verdict_id = self.insert_partial(
            "FAIL", waiver_items=("pkg/a.py", "pkg/b.py", "pkg/c.py"))
        answer = closure_verdict.assess(self.conn, verdict_id)
        self.assertTrue(answer.usable, answer.codes)

    def test_a_not_measured_verdict_with_one_item_named(self):
        verdict_id = self.insert_partial("NOT_MEASURED")
        answer = closure_verdict.assess(self.conn, verdict_id)
        named = " ".join(detail for _code, detail in answer.reasons)
        for path in ("pkg/a.py", "pkg/b.py", "pkg/c.py"):
            self.assertIn(path, named)


class Declared(Base):
    def test_a_declared_change_list_that_does_not_decode_is_undecodable(self):
        self.insert_verdict("PASS", declared_raw="not json")
        self.assertRefused("verdict_undecodable", closure_verdict.assess,
                           self.conn, "V-X")


class OwnerSource(Base):
    """N4: the register decides what an owner source is."""

    def test_a_word_like_governor_is_not_the_owner(self):
        self.insert_verdict("FAIL", items=(("pkg/a.py", "changed"),),
                            repeat=False)
        self.insert_waiver("V-X", "pkg/a.py", source="governor")
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertIn("waiver_not_owner", answer.codes)

    def test_a_transcript_is_not_the_owner(self):
        self.insert_verdict("FAIL", items=(("pkg/a.py", "changed"),),
                            repeat=False)
        self.insert_waiver("V-X", "pkg/a.py", source="transcript:7")
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertIn("waiver_not_owner", answer.codes)

    def test_a_store_id_is_not_the_owner(self):
        self.insert_verdict("FAIL", items=(("pkg/a.py", "changed"),),
                            repeat=False)
        self.insert_waiver("V-X", "pkg/a.py", source="G-1")
        answer = closure_verdict.assess(self.conn, "V-X")
        self.assertFalse(answer.usable)
        self.assertIn("waiver_not_owner", answer.codes)


class Sequence(Base):
    """N5: the last verdict is the last the log recorded, not the last clock."""

    def test_a_later_verdict_with_an_earlier_clock_is_the_one_read(self):
        self.record(verdict="FAIL", items=[("pkg/a.py", "changed")])
        self.ledger.record_verdict(
            self.conn, verdict_id="V-2", sprint=SPRINT, a_run="RUN-A",
            a_tree_sha=A_TREE, verdict="FAIL", compared_paths=("pkg/a.py",),
            b_run="RUN-B", b_tree_sha=B_TREE,
            items=[("I-9", "pkg/a.py", "changed")],
            waivers=[("pkg/a.py", OWNER_A, "acceptable")],
            at="2020-01-01T00:00:00")
        answer = closure_verdict.assess_sprint(self.conn, SPRINT)
        self.assertEqual(answer.verdict_id, "V-2")
        self.assertTrue(answer.usable, answer.codes)
