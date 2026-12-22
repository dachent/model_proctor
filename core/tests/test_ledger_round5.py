#!/usr/bin/env python3
"""test_ledger_round5 — `record_verdict`'s one table, and the digest's last holes.

The table is AB-1's (plan line 183) and is written out in
`docs/steps/S2-P02.md`. Every row is tested for **both** verdicts that carry it
(PASS and NO OUTPUT CHANGE), plus the shapes, the waivers and the repeat A.

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import contract_suite as suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402

NOW = "2026-12-21T00:00:00"
MANIFEST = "docs/g0/manifest.json"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-ledger5-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._made = 0

    def store(self):
        self._made += 1
        path = self.tmp / "state" / ("c%d.db" % self._made)
        store = ledger.Ledger.create(path, at=NOW)
        self.addCleanup(store.close)
        suite.seed(store)
        conn = store.connection()
        for run_id, arm, tree, status in (
                ("A", "A", "ta", "complete"), ("A2", "A", "ta", "complete"),
                ("AX", "A", "tOTHER", "complete"),
                ("AQ", "A", "ta", "running"),
                ("B", "B", "tb", "complete"), ("B2", "B", "ta", "complete")):
            store.record_ab_run(conn, run_id, arm, tree, "m" * 64,
                                sprint="s", status=status)
        return store, conn

    def verdict(self, store, conn, verdict, items, waivers=(), repeat="A2",
                declared=None, paths=("p", "q"), verdict_id="V"):
        return store.record_verdict(
            conn, verdict_id, "s", "A", "ta", verdict, list(paths),
            b_run="B", b_tree_sha="tb", a_repeat_run=repeat,
            planted_checked=1, items=items,
            declared_changes=declared, waivers=waivers)


class Table(Base):
    """One row of AB-1's table at a time, for PASS and for NO OUTPUT CHANGE."""

    BOTH = ("PASS", "NO OUTPUT CHANGE")

    def test_every_compared_path_has_exactly_one_item(self):
        for verdict in self.BOTH:
            with self.subTest(verdict=verdict):
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused):
                    self.verdict(store, conn, verdict, [("i", "p", "same")])
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused):
                    self.verdict(store, conn, verdict,
                                 [("i", "p", "same"), ("j", "p", "same"),
                                  ("k", "q", "same")])
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused):
                    self.verdict(store, conn, verdict,
                                 [("i", "p", "same"), ("j", "q", "same"),
                                  ("k", "zz", "same")])
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused):
                    self.verdict(store, conn, verdict, [])

    def test_same(self):
        for verdict in self.BOTH:
            with self.subTest(verdict=verdict):
                store, conn = self.store()
                made = self.verdict(store, conn, verdict,
                                    [("i", "p", "same"), ("j", "q", "same")])
                self.assertTrue(made.event_id)

    def test_same_but_declared_is_the_declared_change_missing(self):
        for verdict in self.BOTH:
            with self.subTest(verdict=verdict):
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.verdict(store, conn, verdict,
                                 [("i", "p", "same"), ("j", "q", "same")],
                                 declared=["p"])
                self.assertEqual(caught.exception.code, ifc.STALE_REVISION)

    def test_changed_and_added(self):
        for verdict in ("PASS", "NO OUTPUT CHANGE"):
            for result in ("changed", "added"):
                with self.subTest(verdict=verdict, result=result):
                    store, conn = self.store()
                    items = [("i", "p", result), ("j", "q", "same")]
                    if verdict == "NO OUTPUT CHANGE":
                        with self.assertRaises(ifc.InterfaceRefused):
                            self.verdict(store, conn, verdict, items)
                        continue
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        self.verdict(store, conn, verdict, items)
                    self.assertEqual(caught.exception.code, ifc.STALE_REVISION)
                    made = self.verdict(store, conn, verdict, items,
                                        declared=["p"])
                    self.assertTrue(made.event_id)
                    store, conn = self.store()
                    made = self.verdict(store, conn, verdict, items,
                                        waivers=[("p", "C-1", "owner ok")])
                    self.assertTrue(made.event_id)
                    # a waiver for one item does not cover another changed path
                    store, conn = self.store()
                    with self.assertRaises(ifc.InterfaceRefused):
                        self.verdict(store, conn, verdict,
                                     [("i", "p", result), ("j", "q", result)],
                                     waivers=[("q", "C-1", "ok")])

    def test_missing_and_not_measured(self):
        for verdict in self.BOTH:
            for result in ("missing", "not_measured"):
                with self.subTest(verdict=verdict, result=result):
                    store, conn = self.store()
                    items = [("i", "p", result), ("j", "q", "same")]
                    with self.assertRaises(ifc.InterfaceRefused):
                        self.verdict(store, conn, verdict, items)
                    made = self.verdict(store, conn, verdict, items,
                                        waivers=[("p", "C-1", "owner ok")])
                    self.assertTrue(made.event_id)
                    self.assertIsNotNone(store.waiver_for(conn, "V", "p"),
                                         "the waiver the verdict relied on was "
                                         "not stored")
                    # a waiver for one unmeasured path leaves the other open
                    store, conn = self.store()
                    with self.assertRaises(ifc.InterfaceRefused):
                        self.verdict(store, conn, verdict,
                                     [("i", "p", result), ("j", "q", result)],
                                     waivers=[("q", "C-1", "ok")])

    def test_a_declared_change_without_an_item_is_refused(self):
        for verdict in self.BOTH:
            with self.subTest(verdict=verdict):
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused):
                    self.verdict(store, conn, verdict,
                                 [("i", "p", "same"), ("j", "q", "changed")],
                                 declared=["q", "zz"])

    def test_no_output_change_declares_nothing(self):
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "NO OUTPUT CHANGE",
                         [("i", "p", "same"), ("j", "q", "same")],
                         declared=["p"])


class Waivers(Base):
    def test_a_waiver_needs_a_real_source_and_text(self):
        for source, text in (("", "ok"), ("   ", "ok"), (None, "ok"),
                             ("C-1", ""), ("C-1", "  "), ("C-1", None)):
            with self.subTest(source=source, text=text):
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused):
                    self.verdict(store, conn, "PASS",
                                 [("i", "p", "not_measured"),
                                  ("j", "q", "same")],
                                 waivers=[("p", source, text)])

    def test_a_waiver_names_an_item_of_this_verdict_that_is_not_same(self):
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "PASS",
                         [("i", "p", "same"), ("j", "q", "same")],
                         waivers=[("zz", "C-1", "ok")])
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "PASS",
                         [("i", "p", "same"), ("j", "q", "same")],
                         waivers=[("p", "C-1", "ok")])

    def test_one_waiver_per_item(self):
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "PASS",
                         [("i", "p", "not_measured"), ("j", "q", "same")],
                         waivers=[("p", "C-1", "ok"), ("p", "C-2", "again")])

    def test_any_waiver_does_not_cover_any_item(self):
        """The mutant "any waiver covers any item": a waiver for q leaves p open."""
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.verdict(store, conn, "PASS",
                         [("i", "p", "not_measured"), ("j", "q", "missing")],
                         waivers=[("q", "C-1", "ok")])
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)


class Repeat(Base):
    def test_a_repeat_a_is_required_and_must_be_this_run(self):
        for repeat, code in ((None, ifc.ARGUMENT_MISSING),
                             ("A", ifc.ARGUMENT_MISSING),
                             ("AX", ifc.ARGUMENT_MISSING),
                             ("AQ", ifc.STALE_REVISION),
                             ("B2", ifc.ARGUMENT_MISSING),
                             ("nope", ifc.ARGUMENT_MISSING)):
            with self.subTest(repeat=repeat):
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.verdict(store, conn, "PASS",
                                 [("i", "p", "same"), ("j", "q", "same")],
                                 repeat=repeat)
                self.assertEqual(caught.exception.code, code)
                if repeat is None:
                    self.assertIn("repeated A", str(caught.exception))


class Shapes(Base):
    def test_generators_are_not_lost(self):
        store, conn = self.store()
        made = self.verdict(store, conn, "PASS",
                            (x for x in [("i", "p", "same"),
                                         ("j", "q", "same")]),
                            waivers=(x for x in []),
                            declared=(x for x in []))
        self.assertTrue(made.event_id)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ab_items").fetchone()[0],
                         2)
        store, conn = self.store()
        made = self.verdict(store, conn, "PASS",
                            (x for x in [("i", "p", "not_measured"),
                                         ("j", "q", "same")]),
                            waivers=(x for x in [("p", "C-1", "ok")]))
        self.assertTrue(made.event_id)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM waivers").fetchone()[0],
                         1)
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "PASS",
                         (x for x in [("i", "p", "not_measured"),
                                      ("j", "q", "same")]))

    def test_a_fail_may_carry_what_it_likes_but_not_a_blank_waiver(self):
        store, conn = self.store()
        made = self.verdict(store, conn, "FAIL",
                            [("i", "p", "changed")], repeat=None)
        self.assertTrue(made.event_id)
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused):
            self.verdict(store, conn, "FAIL",
                         [("i", "p", "not_measured")], repeat=None,
                         waivers=[("p", "", "")])


class OtherVerdicts(Base):
    """The result rows judge PASS and NO OUTPUT CHANGE only (round 6)."""

    def test_a_fail_may_carry_not_measured_and_missing(self):
        for results in (("changed", "not_measured"), ("changed", "missing")):
            with self.subTest(results=results):
                store, conn = self.store()
                items = [("i", "p", results[0]), ("j", "q", results[1])]
                made = self.verdict(store, conn, "FAIL", items, repeat=None)
                self.assertTrue(made.event_id)
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM ab_items").fetchone()[0], 2)

    def test_a_not_measured_verdict_takes_a_not_measured_item(self):
        store, conn = self.store()
        made = self.verdict(store, conn, "NOT_MEASURED",
                            [("i", "p", "not_measured")], repeat=None)
        self.assertTrue(made.event_id)

    def test_an_incomplete_verdict_takes_a_missing_item(self):
        store, conn = self.store()
        made = self.verdict(store, conn, "INCOMPLETE",
                            [("i", "p", "missing")], repeat=None)
        self.assertTrue(made.event_id)

    def test_after_such_a_fail_a_pass_on_the_same_trees_is_refused(self):
        store, conn = self.store()
        self.verdict(store, conn, "FAIL",
                     [("i", "p", "changed"), ("j", "q", "not_measured")],
                     repeat=None)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.verdict(store, conn, "PASS",
                         [("i", "p", "same"), ("j", "q", "same")])
        self.assertEqual(caught.exception.code, ifc.STALE_REVISION)


SURROGATE = chr(0xD800)


class Types6(Base):
    """Wrong types are refused by name, never raw (round 6)."""

    def record(self, store, conn, **kwargs):
        values = {"paths": ["p", "q"], "items": [("i", "p", "same"),
                                                 ("j", "q", "same")],
                  "waivers": (), "declared": [], "verdict": "PASS"}
        values.update(kwargs)
        return store.record_verdict(
            conn, "V", "s", "A", "ta", values["verdict"],
            values["paths"], b_run="B", b_tree_sha="tb", a_repeat_run="A2",
            planted_checked=1, items=values["items"],
            waivers=values["waivers"], declared_changes=values["declared"])

    def test_numbers_are_refused_by_name(self):
        for field in ("paths", "items", "waivers", "declared"):
            for value in (5, 3.5, object()):
                with self.subTest(field=field, value=type(value).__name__):
                    store, conn = self.store()
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        self.record(store, conn, **{field: value})
                    self.assertEqual(caught.exception.code,
                                     ifc.ARGUMENT_MISSING)

    def test_a_string_is_not_a_list_of_paths(self):
        for field in ("paths", "declared"):
            with self.subTest(field=field):
                store, conn = self.store()
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.record(store, conn, **{field: "pq"})
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_none_is_empty_for_items_and_waivers_and_refused_for_paths(self):
        store, conn = self.store()
        made = self.record(store, conn, verdict="FAIL", items=None,
                           waivers=None, declared=None)
        self.assertTrue(made.event_id)
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.record(store, conn, paths=None)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_text_that_cannot_be_encoded_is_refused(self):
        bad = "p" + SURROGATE
        for kwargs in ({"paths": [bad]}, {"declared": [bad]},
                       {"items": [("i", bad, "same")], "declared": [bad]},
                       {"waivers": [("p", bad, "ok")]},
                       {"waivers": [("p", "C-1", bad)]}):
            with self.subTest(case=sorted(kwargs)):
                store, conn = self.store()
                values = {"verdict": "FAIL", "items": [("i", "p", "missing")]}
                values.update(kwargs)
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    self.record(store, conn, **values)
                self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Digest(Base):
    def test_a_later_fail_or_not_converged_withdraws_whatever_the_count(self):
        for verdict in ("FAIL", "NOT CONVERGED"):
            with self.subTest(verdict=verdict):
                store, conn = self.store()
                store.record_plan(conn, "P", "PROJ-1", "l", "d" * 64,
                                  state="VERIFIED")
                store.record_plan_round(conn, "r1", "P", 1, "d" * 64, "PASS", 2)
                self.assertEqual(store.plan_digest(conn, "PROJ-1"), "d" * 64)
                store.record_plan_round(conn, "r2", "P", 2, "d" * 64, verdict, 0)
                self.assertIsNone(store.plan_digest(conn, "PROJ-1"))


class ReplyHost:
    def __init__(self, rev, blobs):
        self.rev = rev
        self.blobs = blobs

    def read_blob(self, rev, path):
        if rev != self.rev:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ADAPTER_UNKNOWN, f"no {rev!r}")
        return self.blobs[path]


def repo_blobs(change=None):
    manifest = (ROOT / MANIFEST).read_bytes()
    parsed = json.loads(manifest.decode("utf-8"))
    blobs = {MANIFEST: manifest}
    for entry in parsed["scopes"]:
        blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()
    if change is not None:
        parsed = json.loads(manifest.decode("utf-8"))
        change(parsed)
        blobs[MANIFEST] = json.dumps(parsed).encode("utf-8")
    return blobs


class Legacy(Base):
    def test_a_store_from_before_the_hashes_gets_them_on_the_same_commit(self):
        store, conn = self.store()
        store.import_manifest(conn, ReplyHost("a" * 40, repo_blobs()),
                              "dachent/model_proctor", "main", "a" * 40,
                              at=NOW)
        # a store imported before round 4: its event carries no ruling hashes
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("DROP TRIGGER events_guard_upd")
        import json as _json
        old = conn.execute("SELECT payload FROM events WHERE kind='import'"
                           ).fetchone()[0]
        payload = _json.loads(old)
        payload.pop("ruling_hashes", None)
        conn.execute("UPDATE events SET payload=? WHERE kind='import'",
                     (_json.dumps(payload, sort_keys=True,
                                  separators=(",", ":")),))
        self.assertEqual(store.manifest_rulings(conn), {})
        again = store.import_manifest(conn, ReplyHost("a" * 40, repo_blobs()),
                                      "dachent/model_proctor", "main",
                                      "a" * 40, at=NOW)
        self.assertFalse(again.created)
        self.assertEqual(len(store.manifest_rulings(conn)), 9,
                         "the same commit did not fill the hashes in")

    def test_a_surrogate_in_a_ruling_is_refused(self):
        def change(manifest):
            manifest["rulings"]["D-9"] = "the repo goes \ud800 private"
        store, conn = self.store()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            store.import_manifest(conn, ReplyHost("a" * 40, repo_blobs(change)),
                                  "dachent/model_proctor", "main", "a" * 40,
                                  at=NOW)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
