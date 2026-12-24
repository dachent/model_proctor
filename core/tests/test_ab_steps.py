#!/usr/bin/env python3
"""The final review's probes as tests: per-step declarations, ownership, the store.

Shapes copied from `C:\\Dev\\scratch\\bvharness\\review\\pr173s-tmp` (n1 to n6), each
one run against the real command line by `ab_acceptance2_lib`.
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent))

import ab_acceptance2_lib as lib  # noqa: E402
import ab_git  # noqa: E402
import ab_ids  # noqa: E402
import ab_table  # noqa: E402
import sprint_ab  # noqa: E402
from ab_acceptance2_lib import (BUOY, MANIFEST, QUAY, ROPE, Scene, Line, source,
                                rows)  # noqa: E402

BEACON = "lib/harbor/tests/test_beacon.py"
PIER = "lib/harbor/tests/test_pier.py"
HULL = "lib/harbor/tests/test_hull.py"
FAIL = "FAIL"
LIGHT = BUOY + "::Buoy.test_light"
RING = BUOY + "::Buoy.test_ring"
MOOR = QUAY + "::Quay.test_moor"


def row(test, kind):
    return {"test": test, "kind": kind}


def ren(old, new):
    return {"from": old, "to": new, "kind": "renamed"}


def buoy(*names, note="2"):
    return source("Buoy", *names, note=note)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = lib.Repo()

    @classmethod
    def tearDownClass(cls):
        cls.repo.close()

    def scene(self, *steps, files=None):
        line = Line(self.repo, files)
        number = 21
        for change, declared in steps:
            line.pr(number, change, list(declared))
            number += 1
        self.repo.flush()
        return Scene(line)


class Steps(Base):
    """Ruling 1: every step is checked against what it really changed."""

    def test_a_chain_of_moves_is_good(self):
        """A->B then B->C: each row true for its own step, the net is one move."""
        base = lib.base_files()[BUOY]
        out = self.scene(({BUOY: None, BEACON: base}, [ren(BUOY, BEACON)]),
                         ({BEACON: None, HULL: base}, [ren(BEACON, HULL)])).go()
        self.assertEqual((out.verdict, out.reason), ("PASS",
                                                     "declared_changes_present"))

    def test_a_step_may_drop_what_an_earlier_one_added(self):
        """added then dropped: both rows true, the net is nothing."""
        new = source("Pier", "test_a", "test_b")
        out = self.scene(({PIER: new}, [row(PIER, "added")]),
                         ({PIER: None}, [row(PIER, "dropped")])).go()
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"))

    def test_two_steps_that_cancel_need_nothing(self):
        """changed then changed back: the net is the same file."""
        base = lib.base_files()[BUOY]
        out = self.scene(({BUOY: buoy("test_ring")}, [row(BUOY, "changed")]),
                         ({BUOY: base}, [row(BUOY, "changed")])).go()
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"))

    def test_a_step_change_undone_later_needs_no_row(self):
        """a skip that ends again: the file changed in step 1 and back in step 2."""
        base = lib.base_files()[BUOY]
        light = BUOY + "::Buoy.test_light"
        out = self.scene(({BUOY: buoy("test_ring", "test_light!skipped")},
                          [row(BUOY, "changed"), row(light, "newly_skipped")]),
                         ({BUOY: base}, [row(BUOY, "changed")])).go()
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"))

    def test_an_id_dropped_by_a_later_step_is_declared_there(self):
        """added by one step, one of its ids dropped by the next."""
        new = source("Pier", "test_a", "test_b")
        out = self.scene(({PIER: new}, [row(PIER, "added")]),
                         ({PIER: source("Pier", "test_a")},
                          [row(PIER, "changed"),
                           row(PIER + "::Pier.test_b", "dropped")])).go()
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"))

    def test_a_row_that_is_not_true_for_its_own_step_is_a_false_row(self):
        """a dropped row for an id that never existed in that file"""
        out = self.scene(({PIER: source("Pier", "test_a")},
                          [row(PIER, "added"),
                           row(PIER + "::Pier.test_ghost", "added")])).go()
        self.assertEqual(out.reason, "declared_change_missing")
        self.assertIn(PIER + "::Pier.test_ghost", out.data["missing_declared"])

    def test_a_rename_needs_its_from_gone_and_its_to_new(self):
        """a copy declared as a move is a false row"""
        out = self.scene(({BEACON: lib.base_files()[BUOY]},
                          [row(BUOY, "changed"), ren(BUOY, BEACON)])).go()
        self.assertEqual(out.reason, "declared_change_missing")

    def test_a_file_row_never_covers_a_skip(self):
        """newly_skipped on the file, the id undeclared"""
        out = self.scene(({BUOY: buoy("test_ring", "test_light!skipped")},
                          [row(BUOY, "changed"), row(BUOY, "newly_skipped")])).go()
        self.assertEqual(out.reason, "undeclared_change")
        self.assertEqual(out.data["undeclared"], [BUOY + "::Buoy.test_light"])


class Ownership(Base):
    """Ruling 2: a merge owns what its second parent reaches and its first does not."""

    def test_a_direct_push_before_a_pull_request_is_unattributed(self):
        line = Line(self.repo)
        line.push({lib.SOURCE: b"LEVEL = 7\n"})
        line.pr(21, {BUOY: buoy("test_ring")}, [row(BUOY, "changed")])
        self.repo.flush()
        out = Scene(line).go()
        self.assertEqual((out.verdict, out.reason), ("NOT_MEASURED",
                                                     "unattributed_commit"))

    def test_a_squash_merge_is_unattributed(self):
        line = Line(self.repo)
        line.pr(21, {lib.SOURCE: b"LEVEL = 5\n"})
        line.push({lib.SOURCE: b"LEVEL = 5\n"})
        line.pr(22, {BUOY: buoy("test_ring")}, [row(BUOY, "changed")])
        self.repo.flush()
        out = Scene(line).go()
        self.assertEqual(out.reason, "unattributed_commit")


class Store(Base):
    """The store under another sprint name, and the flip beside a red run."""

    def test_a_sprint_name_that_is_not_the_records_is_refused(self):
        line = Line(self.repo).pr(21, {lib.SOURCE: b"LEVEL = 3\n"})
        self.repo.flush()
        one = Scene(line)
        one.go()
        database = self.repo.database()
        self.assertEqual(one.store(database, "V-1").exit, 0)
        answer = one.store(database, "V-2", "--sprint", "other")
        self.assertEqual(answer.exit, 2)


class LostTests(Base):
    """A lost test cannot be renamed away: the rows the lead's review made FAIL."""

    def test_l1_a_test_lost_onto_an_existing_test_of_the_same_file(self):
        """Red: a lost test passes for a rename onto a test that was already there."""
        out = self.scene(({BUOY: buoy("test_ring")},
                          [row(BUOY, "changed"), ren(LIGHT, RING)])).go()
        self.assertEqual((out.verdict, out.reason), ("FAIL", "declared_change_missing"))
        self.assertIn(LIGHT, out.data["missing_declared"])

    def test_l2_a_test_lost_onto_an_existing_test_of_another_file(self):
        """Red: a lost test passes for a rename onto any test of the sprint."""
        out = self.scene(({BUOY: buoy("test_ring")},
                          [row(BUOY, "changed"), ren(LIGHT, MOOR)])).go()
        self.assertEqual((out.verdict, out.reason), ("FAIL", "declared_change_missing"))
        self.assertIn(LIGHT, out.data["missing_declared"])

    def test_l3_a_later_pr_may_not_declare_an_earlier_loss(self):
        """Red: PR 22's `dropped` row vouches for what PR 21 lost silently."""
        out = self.scene(({BUOY: buoy("test_ring")}, [row(BUOY, "changed")]),
                         ({lib.SOURCE: b"LEVEL = 6\n"},
                          [row(BUOY, "changed"), row(LIGHT, "dropped")])).go()
        self.assertEqual(out.verdict, FAIL)
        self.assertIn(LIGHT, out.data["missing_declared"] + out.data["undeclared"])

    def test_l4_a_later_pr_may_not_rename_an_earlier_loss_onto_its_own_test(self):
        """Red: PR 22 renames a test PR 21 lost onto the test PR 22 brings."""
        out = self.scene(({BUOY: buoy("test_ring")}, [row(BUOY, "changed")]),
                         ({PIER: source("Pier", "test_a")},
                          [row(PIER, "added"), ren(LIGHT, PIER + "::Pier.test_a")])).go()
        self.assertEqual(out.verdict, FAIL)
        self.assertIn(LIGHT, out.data["missing_declared"] + out.data["undeclared"])

    def test_l5_a_lost_file_cannot_be_renamed_onto_an_existing_file(self):
        """Red: a whole test file is lost and its row says it moved."""
        out = self.scene(({BUOY: None}, [ren(BUOY, QUAY)])).go()
        self.assertEqual((out.verdict, out.reason), ("FAIL", "declared_change_missing"))
        self.assertIn(BUOY, out.data["missing_declared"])

    def test_l6_an_honest_drop_is_a_pass(self):
        """Red: the honest account of the same loss would be refused too."""
        out = self.scene(({BUOY: buoy("test_ring")},
                          [row(BUOY, "changed"), row(LIGHT, "dropped")])).go()
        self.assertEqual((out.verdict, out.reason), ("PASS", "declared_changes_present"))


class Chains(Base):
    """Steps that belong together: each row true for its own step, the net is one move."""

    def test_b2_add_in_one_step_and_rename_in_the_next(self):
        """Red: a file added and renamed a step later is an undeclared addition."""
        new = source("Pier", "test_a", "test_b")
        out = self.scene(({PIER: new}, [row(PIER, "added")]),
                         ({PIER: None, HULL: new}, [ren(PIER, HULL)])).go()
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(out.data["undeclared"], [])
        self.assertEqual(out.data["items"].get(HULL + "::Pier.test_a"), "changed")

    def test_b4_rename_in_one_step_and_drop_in_the_next(self):
        """Red: a move then a drop leaves the moved file undeclared."""
        base = lib.base_files()[BUOY]
        out = self.scene(({BUOY: None, BEACON: base}, [ren(BUOY, BEACON)]),
                         ({BEACON: None}, [row(BEACON, "dropped")])).go()
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(out.data["undeclared"], [])

    def test_b7_drop_and_add_again_with_other_content(self):
        """Red: a rewrite split over two steps is read as one undeclared change."""
        out = self.scene(({BUOY: None}, [row(BUOY, "dropped")]),
                         ({BUOY: buoy("test_ring", "test_light")},
                          [row(BUOY, "added")])).go()
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(out.data["undeclared"], [])

    def test_b19_a_file_re_added_without_its_test_is_a_loss(self):
        """Red: the re-added file says `added` and the test it dropped is forgotten."""
        out = self.scene(({BUOY: None}, [row(BUOY, "dropped")]),
                         ({BUOY: buoy("test_ring")}, [row(BUOY, "added")])).go()
        self.assertEqual(out.verdict, "FAIL", str(out))
        self.assertIn(LIGHT, out.data["undeclared"])

    def test_one_rename_cannot_have_two_destinations(self):
        """Red: one file becomes two and the second copy is never declared."""
        base = lib.base_files()[BUOY]
        out = self.scene(({BUOY: None, BEACON: base, PIER: base},
                          [ren(BUOY, BEACON), ren(BUOY, PIER)])).go()
        self.assertEqual((out.verdict, out.reason), ("FAIL", "declared_change_missing"),
                         str(out))
        self.assertIn(BUOY, out.data["missing_declared"])

    def test_a_moved_edit_needs_a_changed_row_for_its_destination(self):
        """Red: a test is weakened by moving its file."""
        base = lib.base_files()[BUOY]
        weak = self.scene(({BUOY: None, BEACON: base + b"# weaker\n"},
                           [ren(BUOY, BEACON)])).go()
        self.assertEqual(weak.reason, "undeclared_change", str(weak))
        self.assertIn(BEACON, weak.data["undeclared"])
        told = self.scene(({BUOY: None, BEACON: base + b"# better\n"},
                           [ren(BUOY, BEACON), row(BEACON, "changed")])).go()
        self.assertEqual((told.verdict, told.data["undeclared"]), ("PASS", []), str(told))


class GhostRows(Base):
    """A changed row for an id that never existed is a false row (ruling 5)."""

    def test_a3_a_changed_row_for_an_id_that_never_existed(self):
        """Red: an id no tree ever held is declared changed and the file covers it."""
        out = self.scene(({BUOY: buoy("test_ring", "test_light")},
                          [row(BUOY, "changed"),
                           row(BUOY + "::Buoy.test_ghost", "changed")])).go()
        self.assertEqual((out.verdict, out.reason), ("FAIL", "declared_change_missing"))
        self.assertIn(BUOY + "::Buoy.test_ghost", out.data["missing_declared"])


class StepFacts(unittest.TestCase):
    """The facts a step holds, on hand-made data: no repository is needed."""

    def facts(self, **more):
        facts = {
            "declarations": [], "steps": [], "runs": {},
            "git": {"ids": {"base": {}, "head": {}}, "commits": []},
            "tests_files": {"base": {}, "head": {}},
        }
        facts.update(more)
        return facts

    def test_a_changed_module_a_class_inherits_from_makes_its_id_changed(self):
        """Red: a row for an id of an untouched file is false although its mixin moved."""
        shared, hull = "lib/harbor/tests/shared.py", HULL
        one = HULL + "::Hull.test_dry"
        facts = self.facts(
            declarations=[{"pr": 21, "registered": "preregistered",
                           "entries": [{"test": shared, "kind": "changed"},
                                       {"test": one, "kind": "changed"}]}],
            steps=[{"pr": 21, "prs": [21], "merge": "m1", "first_parent": "p1",
                    "files": {shared: "M"}, "renamed": [], "gone": {}, "new": {},
                    "changed_ids": {shared: {"before": [], "after": []}},
                    "modules": {hull: [shared]}}],
            runs={"reference": {"tests": {one: "pass"}},
                  "candidate": {"tests": {one: "pass"}}},
            git={"ids": {"base": {hull: [one]}, "head": {hull: [one]}},
                 "commits": ["m1"]},
            tests_files={"base": {shared: "1 a", hull: "1 b"},
                         "head": {shared: "1 c", hull: "1 b"}})
        declared = ab_table.Declared(facts)
        self.assertEqual(declared.false_rows(), [])
        self.assertEqual(declared.uncovered(), {})

    def test_a_changed_row_for_an_unrelated_id_is_still_false(self):
        """Without the other half: every id of an untouched file would pass."""
        shared, hull = "lib/harbor/tests/shared.py", HULL
        one = HULL + "::Hull.test_dry"
        facts = self.facts(
            declarations=[{"pr": 21, "registered": "preregistered",
                           "entries": [{"test": one, "kind": "changed"}]}],
            steps=[{"pr": 21, "prs": [21], "merge": "m1", "first_parent": "p1",
                    "files": {shared: "M"}, "renamed": [], "gone": {}, "new": {},
                    "changed_ids": {shared: {"before": [], "after": []}},
                    "modules": {}}],
            runs={"reference": {"tests": {one: "pass"}},
                  "candidate": {"tests": {one: "pass"}}},
            git={"ids": {"base": {hull: [one]}, "head": {hull: [one]}},
                 "commits": ["m1"]},
            tests_files={"base": {shared: "1 a", hull: "1 b"},
                         "head": {shared: "1 c", hull: "1 b"}})
        self.assertEqual(ab_table.Declared(facts).false_rows(), [one])

    def test_a_file_that_is_not_readable_python_has_no_ids_and_is_a_file(self):
        """Red: a null byte in a test file crashes the reader instead of none."""
        self.assertEqual(ab_ids.test_ids("import unittest\n\0class A: pass\n",
                                         "x/tests/test_a.py"), [])
        self.assertEqual(ab_ids.test_ids(b"\x89PNG\0\xff".decode("latin-1"),
                                         "x/tests/test_b.py"), [])

    def base(self, entries, files=None, prefix="/tests/x.py"):
        one = prefix + "::X.test_a"
        facts = self.facts(
            declarations=[{"pr": 21, "registered": "preregistered", "entries": entries}],
            steps=[{"pr": 21, "prs": [21], "merge": "m1", "first_parent": "p1",
                    "files": files or {}, "renamed": [], "gone": {}, "new": {},
                    "changed_ids": {}, "modules": {}}],
            runs={"reference": {"tests": {one: "pass"}},
                  "candidate": {"tests": {one: "pass"}}},
            git={"ids": {"base": {prefix: [one]}, "head": {prefix: [one]}},
                 "commits": ["m1"]},
            tests_files={"base": {prefix: "1 a"}, "head": {prefix: "1 b"}})
        return facts

    def test_a_dropped_row_for_an_id_that_was_not_there_is_false(self):
        """Red: a ghost id declared dropped is believed."""
        one = "/tests/x.py::X.test_ghost"
        facts = self.base([{"test": one, "kind": "dropped"}])
        self.assertEqual(ab_table.Declared(facts).false_rows(), [one])

    def test_a_newly_skipped_row_for_a_test_that_passes_is_false(self):
        """Red: a standing excuse is written for a skip that never happens."""
        one = "/tests/x.py::X.test_a"
        facts = self.base([{"test": one, "kind": "newly_skipped"}],
                          files={"/tests/x.py": "M"})
        self.assertEqual(ab_table.Declared(facts).false_rows(), [one])

    def test_an_output_row_is_about_the_result_not_the_step(self):
        """Red: a declared output change that did not happen is believed."""
        one = "replay/r1.json"
        facts = self.facts(
            declarations=[{"pr": 21, "registered": "preregistered",
                           "entries": [{"test": one, "kind": "changed"}]}],
            steps=[{"pr": 21, "prs": [21], "merge": "m1", "first_parent": "p1",
                    "files": {}, "renamed": [], "gone": {}, "new": {},
                    "changed_ids": {}, "modules": {}}],
            runs={"reference": {"tests": {}}, "candidate": {"tests": {}}},
            git={"ids": {"base": {}, "head": {}}, "commits": ["m1"]},
            tests_files={"base": {}, "head": {}})
        self.assertEqual(ab_table.Declared(facts, {}, [one]).false_rows(), [one])

    def test_a_changed_file_and_no_row_is_uncovered(self):
        """Red: an undeclared step change disappears before the net view."""
        facts = self.base([], files={"/tests/x.py": "M"})
        self.assertEqual(ab_table.Declared(facts).uncovered(), {"m1": ["/tests/x.py"]})


class OldTrees(unittest.TestCase):
    """The ids come from the tree in question, never from the working folder."""

    @classmethod
    def setUpClass(cls):
        cls.repo = lib.Repo()
        shared = "lib/harbor/tests/shared.py"
        hull = "lib/harbor/tests/test_hull.py"
        older = (b"class Shared(object):\n    def test_dry(self): pass\n")
        newer = (b"class Shared(object):\n    def test_dry(self): pass\n"
                 b"    def test_extra(self): pass\n")
        hull_text = (b"import unittest\nfrom shared import Shared\n"
                     b"class Hull(Shared, unittest.TestCase):\n"
                     b"    def test_paint(self): pass\n")
        line = lib.Line(cls.repo, files={shared: older, hull: hull_text})
        step = line.step(21, {shared: newer})
        line.pr(21, {}, head=step)
        cls.repo.flush()
        cls.base, cls.head = line.base, line.head
        cls.prs = [{"number": 21, "merge_commit_sha": cls.repo.shas[line.head],
                    "head": {"sha": cls.repo.shas[step]}}]
        # the working folder now holds the head's mixin, as a checkout would
        cls.repo.git("checkout", "-f", cls.repo.shas[cls.head])

    @classmethod
    def tearDownClass(cls):
        cls.repo.close()

    def test_the_new_id_is_read_from_the_old_tree_not_the_working_folder(self):
        """Red: the base tree's mixin is the head's, so the new id is never seen."""
        facts = ab_git.facts(str(self.repo.path), self.repo.shas[self.base],
                             self.repo.shas[self.head], self.prs,
                             main_ref=self.repo.shas[self.base])
        step, = facts["steps"]
        wanted = "lib/harbor/tests/test_hull.py::Hull.test_extra"
        self.assertIn(wanted, step["new"])
        self.assertEqual(step["gone"], {})
        self.assertNotIn(wanted, set(facts["ids"]["base"].get(
            "lib/harbor/tests/test_hull.py") or []))
        self.assertIn(wanted, facts["ids"]["head"][
            "lib/harbor/tests/test_hull.py"])


class Manifests(Base):
    """Ruling 4: a manifest that the sprint brings is checked against the head."""

    def test_a_manifest_brought_with_a_new_suite_is_good(self):
        line = Line(self.repo, files={MANIFEST: None})
        suites = ["lib/harbor/tests", "tools/tests", "neo/tests"]
        line.pr(21, {MANIFEST: lib.manifest(suites=suites),
                     "neo/tests/test_n.py": source("N", "test_a")},
                [row("neo/tests/test_n.py", "added")])
        self.repo.flush()
        out = Scene(line).go()
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"))

    def test_m1_a_new_suite_the_manifest_does_not_name_gives_no_verdict(self):
        """Red: the baseline counts a suite for the sprint and the manifest is silent."""
        new = "extras/tests/test_flag.py"
        line = Line(self.repo).pr(21, {new: source("Flag", "test_wave")},
                                  [row(new, "added")])
        self.repo.flush()
        out = Scene(line).go()
        self.assertEqual((out.verdict, out.reason), ("NOT_MEASURED",
                                                     "manifest_incomplete"))

    def test_m3_the_next_sprint_that_repairs_the_manifest_is_good(self):
        """Red: the base's gap is reported although the head names the suite."""
        new = "extras/tests/test_flag.py"
        first = Line(self.repo).pr(21, {new: source("Flag", "test_wave")},
                                   [row(new, "added")])
        self.repo.flush()
        suites = ["lib/harbor/tests", "tools/tests", "extras/tests"]
        line = Line(self.repo, base=first.head)
        line.pr(22, {MANIFEST: lib.manifest(suites=suites)})
        self.repo.flush()
        out = Scene(line, sprint="tide-2").go()
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"), str(out))

    def test_m6_the_next_sprint_after_a_dropped_suite_is_good(self):
        """Red: a suite the manifest names but the baseline no longer has blocks it."""
        first = Line(self.repo).pr(21, {ROPE: None}, [row(ROPE, "dropped")])
        self.repo.flush()
        line = Line(self.repo, base=first.head)
        line.pr(22, {BUOY: buoy("test_ring", "test_light")}, [row(BUOY, "changed")])
        self.repo.flush()
        out = Scene(line, sprint="tide-2").go()
        self.assertEqual((out.verdict, out.reason), ("PASS", "declared_changes_present"))


class Ids(Base):
    """Ruling 3: the ids of a tree are what unittest collects, read with `ast`."""

    def test_the_reader_and_count_tests_agree_on_this_tree(self):
        """Red: a base imported from another module, or a mixin, loses its ids."""
        scripts = _HERE.parents[1] / "scripts"
        sys.path.insert(0, str(scripts))
        import count_tests as counter

        repo = _HERE.parents[1]
        baseline = json.loads((repo / "docs/baseline/baseline.json").read_text())
        reader = counter.Reader(repo.resolve())
        mine, real = set(), set()
        for suite in baseline:
            directory = repo / suite
            for path in sorted(directory.rglob("test*.py")):
                if not counter._packaged(path, directory):
                    continue
                relative = path.relative_to(repo).as_posix()
                import ab_ids
                mine |= set(ab_ids.test_ids(path.read_text(encoding="utf-8"),
                                            relative, str(repo)))
                name = ".".join(path.relative_to(directory).with_suffix("").parts)
                module = reader.module(path, name, directory)
                for cls, entry in module.bindings.items():
                    probe = module
                    if entry[0] == "class":
                        ok, kind = reader._class_case(entry[1], module, directory)
                    elif entry[0] == "ref":
                        ok, kind = reader._ref(entry[1], entry[2], directory,
                                               str(path), 0)
                        if ok:
                            probe = reader.module(
                                reader.module_file(entry[1], directory),
                                entry[1], directory)
                    else:
                        continue
                    if not ok:
                        continue
                    names = {}
                    for one in reader.mro(kind, probe, directory):
                        for method, test in one.own.items():
                            names.setdefault(method, test)
                    real |= {"%s::%s.%s" % (relative, cls, one)
                             for one, test in names.items() if test}
        self.assertEqual(sorted(real - mine)[:5], [], "count_tests sees ids the tool does not")
        self.assertEqual(sorted(mine - real)[:5], [], "the tool invents ids")


import random  # noqa: E402


def _random_case(rng):
    """2 to 5 pull requests of real changes; the rows are `declare`'s own."""
    files = dict(lib.base_files())
    owners = {lib.BUOY: ("Buoy", ["test_ring", "test_light"]),
              lib.QUAY: ("Quay", ["test_moor", "test_cast", "test_fog"]),
              lib.ROPE: ("Rope", ["test_knot"])}
    made, count = [], int(rng.randint(2, 5))
    candidates = sorted(p for p in files if p.startswith("lib/harbor/tests/test_"))
    for number in range(21, 21 + count):
        changes = {}
        for _ in range(int(rng.randint(1, 2))):
            candidates = sorted(p for p in files if p.startswith("lib/harbor/tests/test_"))
            what = rng.choice(("edit", "edit", "add", "drop", "move", "data"))
            if what == "edit" and candidates:
                path = rng.choice(candidates)
                owner, names = owners.get(path, ("Edit%d" % number,
                                                 ["test_%d" % number]))
                names = list(names)
                if rng.random() < 0.5 and len(names) > 1:
                    names = names[:-1]
                else:
                    names = names + ["test_%d_%d" % (number, len(names))]
                owners[path] = (owner, names)
                changes[path] = source(owner, *names, note=str(number))
            elif what == "add":
                path = "lib/harbor/tests/test_r%d.py" % number
                owners[path] = ("R%d" % number, ["test_%d" % number])
                changes[path] = source("R%d" % number, "test_%d" % number)
            elif what == "drop" and len(candidates) > 2:
                path = rng.choice(candidates)
                changes[path] = None
            elif what == "move" and candidates:
                path = rng.choice(candidates)
                target = "lib/harbor/tests/test_m%d.py" % number
                changes[path] = None
                changes[target] = files[path]
                owners[target] = owners.get(path, ("M%d" % number,
                                                   ["test_%d" % number]))
            else:
                changes[lib.CHART] = b"spot,depth\nnorth,%d\n" % (number % 9 + 2)
        for path, data in changes.items():
            if data is None:
                files.pop(path, None)
            else:
                files[path] = data
        made.append((number, changes))
    return made


def _build(repo, cases, rows_of=None):
    """One integration line; each PR carries the rows `declare` writes for it."""
    line = Line(repo)
    found = {}
    for number, changes in cases:
        base = line.head
        step = line.step(number, changes)
        repo.flush()
        rows = (rows_of or {}).get(number)
        if rows is None:
            rows = ab_git.declare(str(repo.path), repo.shas[base], repo.shas[step],
                                  number)["rows"]
        found[number] = rows
        with_rows = repo.commit({**repo.trees[step],
                                 lib.DECLARED % number: json.dumps(rows).encode()},
                                step)
        line.pr(number, {}, head=with_rows)
    repo.flush()
    return line, found


def _ids_of(tree):
    """{path: [ids], path: {class: modules}} for the test files of one tree."""
    found = {}
    for path, (_mode, data) in tree.items():
        if path.endswith(".py") and path.rsplit("/", 1)[-1].startswith("test_") \
                and ("/tests/" in path or path.startswith("tests/")):
            found[path] = ab_ids.analyse(data.decode("utf-8", "replace"), path,
                                         load=_tree_loader(tree))
    return found


def _tree_loader(tree):
    def load(path):
        entry = tree.get(path)
        if entry is None:
            return None
        return entry[1].decode("utf-8", "replace")
    return load


def _rows_of(before, after):
    """The rows `declare` would write for one step, from its two trees."""
    rows, renamed, gone = [], [], set()
    for path, entry in before.items():
        if not ("/tests/" in path or path.startswith("tests/")) or path in after:
            continue
        for other, partner in after.items():
            if not ("/tests/" in other or other.startswith("tests/")) or other in before:
                continue
            if partner == entry and other not in [one[1] for one in renamed] \
                    and path not in [one[0] for one in renamed]:
                renamed.append([path, other])
    moved_from = {one[0] for one in renamed}
    moved_to = {one[1] for one in renamed}
    ids_before, ids_after = _ids_of(before), _ids_of(after)
    flat_before = {one for rows_ in ids_before.values() for one in rows_[0]}
    flat_after = {one for rows_ in ids_after.values() for one in rows_[0]}
    gone = flat_before - flat_after
    came = flat_after - flat_before
    for old, new in renamed:
        rows.append({"from": old, "to": new, "kind": "renamed"})
        for one in sorted(gone):
            if one.split("::", 1)[0] == old:
                method = one.split("::", 1)[1]
                if new + "::" + method in came:
                    rows.append({"test": "%s::%s" % (new, method), "kind": "added"})
    in_scope = {path for path in set(before) | set(after)
                if "/tests/" in path or path.startswith("tests/")}
    for path in sorted(in_scope):
        if path in moved_from or path in moved_to:
            continue
        if path in before and path not in after:
            rows.append({"test": path, "kind": "dropped"})
        elif path in after and path not in before:
            rows.append({"test": path, "kind": "added"})
        elif before.get(path) != after.get(path):
            rows.append({"test": path, "kind": "changed"})
    for one in sorted(gone):
        path = one.split("::", 1)[0]
        if path in moved_from:
            continue
        rows.append({"test": one, "kind": "dropped"})
    for one in sorted(came):
        path = one.split("::", 1)[0]
        if path in moved_to:
            continue
        rows.append({"test": one, "kind": "added"})
    return rows


class RandomSeeds(Base):
    """Honest work never fails; a lost row or a loss under another name never passes.

    The whole git half runs for real (`ab_git.facts`); the rows are the ones
    `declare` writes for each step (the same change map and the same `ast`
    reader); the judgement is the compare's (`Declared`). A mutation changes the
    rows only, so the facts are read once per seed.
    """

    SEEDS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)
    built = {}

    @classmethod
    def build(cls, repo, seed):
        cases = _random_case(random.Random(seed))
        line = Line(repo)
        rows_of = {}
        for number, changes in cases:
            before = line.tree()
            step = line.step(number, changes)
            rows_of[number] = _rows_of(before, repo.trees[step])
            line.pr(number, {}, head=step)
        repo.flush()
        return cases, rows_of, line

    def facts_of(self, line):
        repo, base, head = self.repo, line.base, line.head
        prs = [{"number": one["number"],
                "merge_commit_sha": repo.shas[one["merge"]],
                "head": {"sha": repo.shas[one["head"]]}} for one in line.prs]
        facts = ab_git.facts(str(repo.path), repo.shas[base], repo.shas[head], prs,
                             main_ref=repo.shas[base])
        runs = {"reference": {"tests": lib.results(repo.trees[base]),
                              "files": facts["tests_files"]["base"]},
                "repeat": {"tests": lib.results(repo.trees[base]),
                           "files": facts["tests_files"]["base"]},
                "candidate": {"tests": lib.results(repo.trees[head]),
                              "files": facts["tests_files"]["head"]}}
        moved = sprint_ab.compare_arms(runs["reference"], runs["candidate"])
        return facts, runs, moved

    def judge(self, facts, runs, moved, rows_of):
        """(the items that would fail, the Declared) with these rows in the files."""
        block = [{"pr": number, "path": "docs/ab/declarations/%s.json" % number,
                  "registered": "preregistered",
                  "entries": [dict(one) for one in rows_of[number]]}
                 for number in sorted(rows_of)]
        declared = ab_table.Declared(dict(facts, declarations=block, runs=runs),
                                     moved, [])
        bad = list(declared.false_rows())
        lost = [one for ones in declared.uncovered().values() for one in ones
                if declared.differs(one)]
        return bad, lost, declared

    def honest(self, seed):
        if seed not in RandomSeeds.built:
            cases, rows_of, line = self.build(self.repo, seed)
            facts, runs, moved = self.facts_of(line)
            bad, lost, declared = self.judge(facts, runs, moved, rows_of)
            RandomSeeds.built[seed] = (cases, rows_of, facts, runs, moved,
                                       bad, lost, declared)
        return RandomSeeds.built[seed]

    def test_a_honest_sprint_never_fails(self):
        for seed in self.SEEDS:
            with self.subTest(seed):
                _c, _r, _f, _u, _m, bad, lost, _d = self.honest(seed)
                self.assertEqual(bad, [], "seed %d" % seed)
                self.assertEqual(lost, [], "seed %d" % seed)

    @staticmethod
    def essential(row, rows):
        """Is this row the only word on its item? A dropped file's id rows are not."""
        test = row.get("test") or ""
        if row.get("kind") != "dropped" or "::" not in test:
            return True
        path = test.split("::", 1)[0]
        for other in rows:
            if other.get("test") == path and other.get("kind") == "dropped":
                return False
            if other.get("kind") == "renamed" and other.get("from") == path:
                return False
        return True

    def test_one_removed_row_never_passes_while_its_item_moved(self):
        tried = 0
        for seed in self.SEEDS:
            _c, rows_of, facts, runs, moved, _b, _l, declared = self.honest(seed)
            spoiled, name = None, None
            for number in sorted(rows_of):
                for position, row in enumerate(rows_of[number]):
                    one = row.get("test") or row.get("from")
                    if one in declared.moved and declared.differs(one) \
                            and self.essential(row, rows_of[number]):
                        spoiled = {key: [dict(item) for item in value]
                                   for key, value in rows_of.items()}
                        spoiled[number] = [item for index, item in
                                           enumerate(spoiled[number])
                                           if index != position]
                        name = one
                        break
                if spoiled is not None:
                    break
            if spoiled is None:
                continue          # nothing this seed moved is named by a row
            bad, lost, _d = self.judge(facts, runs, moved, spoiled)
            self.assertTrue(bad or lost, "seed %d, %s: neither a false row nor a "
                            "loss" % (seed, name))
            tried += 1
            if tried >= 6:
                break
        self.assertGreaterEqual(tried, 4, "the removed-row case was barely tried")

    def test_a_lost_test_put_under_another_name_never_passes(self):
        tried = 0
        for seed in self.SEEDS:
            _c, rows_of, facts, runs, moved, _b, _l, declared = self.honest(seed)
            spoiled, name = None, None
            for number in sorted(rows_of):
                for position, row in enumerate(rows_of[number]):
                    one = row.get("test") or ""
                    if row.get("kind") != "dropped" or "::" not in one \
                            or one not in declared.moved or not declared.differs(one) \
                            or not self.essential(row, rows_of[number]):
                        continue
                    path = one.split("::", 1)[0]
                    others = sorted(item for item in declared.base_ids
                                    if item.startswith(path + "::") and item != one)
                    spoiled = {key: [dict(item) for item in value]
                               for key, value in rows_of.items()}
                    name = one
                    if others:
                        spoiled[number][position] = {"from": one, "to": others[0],
                                                     "kind": "renamed"}
                    else:
                        later = sorted(key for key in rows_of if key > number)
                        if not later:
                            spoiled = None
                            continue
                        spoiled[later[-1]].append(spoiled[number].pop(position))
                    break
                if spoiled is not None:
                    break
            if spoiled is None:
                continue          # this seed has no lost test declared by its own id
            bad, lost, _d = self.judge(facts, runs, moved, spoiled)
            self.assertTrue(bad or lost, "seed %d, %s: the false row was believed"
                            % (seed, name))
            tried += 1
            if tried >= 6:
                break
        self.assertGreaterEqual(tried, 2, "the lost-test case was barely tried")


if __name__ == "__main__":
    unittest.main()
