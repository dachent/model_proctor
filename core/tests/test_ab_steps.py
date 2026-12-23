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
from ab_acceptance2_lib import (BUOY, MANIFEST, Scene, Line, source, rows)  # noqa: E402

BEACON = "lib/harbor/tests/test_beacon.py"
PIER = "lib/harbor/tests/test_pier.py"
HULL = "lib/harbor/tests/test_hull.py"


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



if __name__ == "__main__":
    unittest.main()
