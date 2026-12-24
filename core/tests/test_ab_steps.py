#!/usr/bin/env python3
"""The ruling's cases: the judgement on hand-made step facts, git only where it is read.

Everything that tests the judgement (rows, false rows, uncovered, the net view,
the random seeds) runs on step facts made here, with no repository and no
command line. A repository is used only for what reads git: `step_facts` (an id
from an old tree, a mixin's modules), ownership, the manifest and the store.
"""
import hashlib
import json
import random
import sys
import types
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


def step(prs, files=None, gone=None, new=None, renamed=None, modules=None,
         changed_ids=None):
    """One step's facts, as `ab_git.step_facts` writes them."""
    number = prs[-1]
    return {"pr": number, "prs": list(prs), "merge": "m%d" % number,
            "first_parent": "m%d" % (number - 1) if number > 21 else "base",
            "files": dict(files or {}), "renamed": [list(pair) for pair in renamed or []],
            "gone": dict(gone or {}), "new": dict(new or {}),
            "changed_ids": dict(changed_ids or {}), "modules": dict(modules or {})}


def sprint(steps, _rows, before, after, files=None, outputs=(), ids=None):
    """The facts of one hand-made sprint: its steps, its rows and its two arms."""
    base_files, head_files = files or ({}, {})
    base_ids, head_ids = ids or (list(before), list(after))
    return {"steps": list(steps),
            "runs": {"reference": {"tests": dict(before), "files": dict(base_files)},
                     "repeat": {"tests": dict(before), "files": dict(base_files)},
                     "candidate": {"tests": dict(after), "files": dict(head_files)}},
            "git": {"ids": {"base": {"all": sorted(base_ids)},
                            "head": {"all": sorted(head_ids)}},
                    "commits": [one["merge"] for one in reversed(steps)]},
            "tests_files": {"base": dict(base_files), "head": dict(head_files)}}


def judge(facts, rows_of, outputs=()):
    """What compare decides from these facts: (verdict, reason, missing, undeclared)."""
    wired = dict(facts)
    wired["declarations"] = [
        {"pr": number, "path": "docs/ab/declarations/%s.json" % number,
         "registered": "preregistered",
         "entries": [dict(one) for one in rows_of.get(number, [])]}
        for number in sorted(rows_of)]
    runs = wired["runs"]
    moved = sprint_ab.compare_arms(runs["reference"], runs["candidate"], outputs)
    declared = ab_table.Declared(wired, moved, outputs)
    missing = list(declared.false_rows())
    groups = {}
    for one in declared.rows:
        if one.get("kind") == "renamed" and declared.true(one):
            for where in declared.step_of(one):
                groups.setdefault(id(where), []).append(one)
    for group in groups.values():
        froms = [one["from"] for one in group]
        tos = [one["to"] for one in group]
        for one in group:
            if froms.count(one["from"]) > 1 or tos.count(one["to"]) > 1:
                missing.append(one["from"])
    missing = sorted(set(one for one in missing if one))
    before, after = ab_table.results_of(runs["reference"]), ab_table.results_of(runs["candidate"])
    undeclared = {one for ones in declared.uncovered().values() for one in ones}
    for name, state in moved.items():
        if name in undeclared:
            continue
        if name in declared.unseen and state in (ab_table.ADDED, ab_table.GONE):
            if not declared.names_id(name):
                undeclared.add(name)
            continue
        if name in outputs:
            happened = ab_table.happening(state, None, None, True)
        elif "::" in name:
            was, now = before.get(name), after.get(name)
            if state == ab_table.CHANGED:
                if was == now:
                    continue
                happened = ab_table.happening(state, was, now, False)
            elif state == ab_table.ADDED and now == "skipped":
                happened = "added_skipped"
            else:
                continue
        else:
            continue
        kinds, _rename = declared.kinds(name)
        _item, effect = ab_table.judge_item(happened, kinds)
        if effect == "fail":
            undeclared.add(name)
    for path in sorted(undeclared):
        if "::" in path or not declared.is_moved_edit(path):
            continue
        source_path = declared.rename_source(path)
        if any(one.startswith(path + "::")
               or (source_path and one.startswith(source_path + "::"))
               for one in undeclared if one != path):
            undeclared.discard(path)
    if missing:
        return FAIL, "declared_change_missing", missing, sorted(undeclared)
    if undeclared:
        return FAIL, "undeclared_change", missing, sorted(undeclared)
    if moved:
        return "PASS", "declared_changes_present", missing, []
    return "NO OUTPUT CHANGE", "no_output_change_or_none_declared", missing, []


class LostTests(unittest.TestCase):
    """A lost test cannot be renamed away."""

    def test_l1_a_test_lost_onto_an_existing_test_of_the_same_file(self):
        facts = sprint([step([21], files={BUOY: "M"}, gone={LIGHT: BUOY})], {},
                       {RING: "pass", LIGHT: "pass"}, {RING: "pass"},
                       ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, reason, missing, undeclared = judge(facts, {21: [
            row(BUOY, "changed"), ren(LIGHT, RING)]})
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertIn(LIGHT, missing)

    def test_l2_a_test_lost_onto_an_existing_test_of_another_file(self):
        facts = sprint([step([21], files={BUOY: "M"}, gone={LIGHT: BUOY})],
                       {}, {RING: "pass", LIGHT: "pass", MOOR: "pass"},
                       {RING: "pass", MOOR: "pass"},
                       ({BUOY: "1 a", QUAY: "2 q"}, {BUOY: "1 b", QUAY: "2 q"}))
        verdict, reason, missing, _u = judge(facts, {21: [
            row(BUOY, "changed"), ren(LIGHT, MOOR)]})
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertIn(LIGHT, missing)

    def test_l3_a_later_pr_may_not_declare_an_earlier_loss(self):
        facts = sprint(
            [step([21], files={BUOY: "M"}, gone={LIGHT: BUOY}), step([22])],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(BUOY, "changed")],
            22: [row(BUOY, "changed"), row(LIGHT, "dropped")]})
        self.assertEqual(verdict, FAIL)
        self.assertIn(LIGHT, missing + undeclared)

    def test_l4_a_later_pr_may_not_rename_an_earlier_loss_onto_its_own_test(self):
        brand = PIER + "::Pier.test_a"
        facts = sprint(
            [step([21], files={BUOY: "M"}, gone={LIGHT: BUOY}),
             step([22], files={PIER: "A"}, new={brand: PIER})],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass", brand: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 b", PIER: "2 p"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(BUOY, "changed")],
            22: [row(PIER, "added"), ren(LIGHT, brand)]})
        self.assertEqual(verdict, FAIL)
        self.assertIn(LIGHT, missing + undeclared)

    def test_l5_a_lost_file_cannot_be_renamed_onto_an_existing_file(self):
        facts = sprint([step([21], files={BUOY: "D"}, gone={RING: BUOY, LIGHT: BUOY})],
                       {}, {RING: "pass", LIGHT: "pass", MOOR: "pass"},
                       {MOOR: "pass"}, ({BUOY: "1 a", QUAY: "2 q"}, {QUAY: "2 q"}))
        verdict, reason, missing, undeclared = judge(facts, {21: [ren(BUOY, QUAY)]})
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertIn(BUOY, missing)
        self.assertIn(BUOY, undeclared)

    def test_l6_an_honest_drop_is_a_pass(self):
        facts = sprint([step([21], files={BUOY: "M"}, gone={LIGHT: BUOY})],
                       {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass"},
                       ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, reason, _m, undeclared = judge(facts, {21: [
            row(BUOY, "changed"), row(LIGHT, "dropped")]})
        self.assertEqual((verdict, reason, undeclared),
                         ("PASS", "declared_changes_present", []))


class Chains(unittest.TestCase):
    """Steps that belong together: each row true for its own step."""

    def test_a_test_renamed_then_lost_stays_lost(self):
        lamp = BUOY + "::Buoy.test_lamp"
        facts = sprint(
            [step([21], files={BUOY: "M"}, gone={LIGHT: BUOY}, new={lamp: BUOY}),
             step([22], files={BUOY: "M"}, gone={lamp: BUOY})],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 c"}))
        verdict, reason, _m, undeclared = judge(facts, {
            21: [row(BUOY, "changed"), ren(LIGHT, lamp)],
            22: [row(BUOY, "changed")]})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertEqual(undeclared, [lamp])

    def test_a_file_moved_then_deleted_stays_undeclared(self):
        beacon = {one: BEACON for one in (BEACON + "::Buoy.test_ring",
                                          BEACON + "::Buoy.test_light")}
        facts = sprint(
            [step([21], files={BUOY: "D", BEACON: "A"},
                  gone={RING: BUOY, LIGHT: BUOY}, new=beacon, renamed=[[BUOY, BEACON]]),
             step([22], files={BEACON: "D"}, gone=dict(beacon))],
            {}, {RING: "pass", LIGHT: "pass"}, {},
            ({BUOY: "1 a"}, {}))
        verdict, reason, _m, undeclared = judge(facts, {
            21: [ren(BUOY, BEACON)], 22: []})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertIn(BEACON + "::Buoy.test_light", undeclared)

    def test_move_a_silent_loss_then_move_again_stays_undeclared(self):
        beacon = {one: BEACON for one in (BEACON + "::Buoy.test_ring",
                                          BEACON + "::Buoy.test_light")}
        hull = {one: HULL for one in (HULL + "::Buoy.test_ring",)}
        facts = sprint(
            [step([21], files={BUOY: "D", BEACON: "A"},
                  gone={RING: BUOY, LIGHT: BUOY}, new=beacon, renamed=[[BUOY, BEACON]]),
             step([22], files={BEACON: "M"}, gone={BEACON + "::Buoy.test_light": BEACON}),
             step([23], files={BEACON: "D", HULL: "A"},
                  gone={BEACON + "::Buoy.test_ring": BEACON},
                  new=hull, renamed=[[BEACON, HULL]])],
            {}, {RING: "pass", LIGHT: "pass"}, {HULL + "::Buoy.test_ring": "pass"},
            ({BUOY: "1 a"}, {HULL: "1 b"}))
        verdict, _reason, _m, undeclared = judge(facts, {
            21: [ren(BUOY, BEACON)], 22: [], 23: [ren(BEACON, HULL)]})
        self.assertEqual(verdict, FAIL)
        self.assertIn(BEACON + "::Buoy.test_light", undeclared)

    def test_a_move_reverted_and_made_again_is_a_pass(self):
        beacon = {one: BEACON for one in (BEACON + "::Buoy.test_ring",
                                          BEACON + "::Buoy.test_light")}
        back = {one: BUOY for one in (RING, LIGHT)}
        facts = sprint(
            [step([21], files={BUOY: "D", BEACON: "A"},
                  gone={RING: BUOY, LIGHT: BUOY}, new=beacon, renamed=[[BUOY, BEACON]]),
             step([22], files={BUOY: "A", BEACON: "D"},
                  gone=dict(beacon), new=dict(back), renamed=[[BEACON, BUOY]]),
             step([23], files={BUOY: "D", BEACON: "A"},
                  gone=dict(back), new=dict(beacon), renamed=[[BUOY, BEACON]])],
            {}, {RING: "pass", LIGHT: "pass"}, {one: "pass" for one in beacon},
            ({BUOY: "1 a"}, {BEACON: "1 a"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [ren(BUOY, BEACON)], 22: [ren(BEACON, BUOY)], 23: [ren(BUOY, BEACON)]})
        self.assertEqual((verdict, missing, undeclared), ("PASS", [], []))

    def test_b2_add_in_one_step_and_rename_in_the_next(self):
        deck = PIER + "::Pier.test_a", PIER + "::Pier.test_b"
        hull = HULL + "::Pier.test_a", HULL + "::Pier.test_b"
        facts = sprint(
            [step([21], files={PIER: "A"}, new={one: PIER for one in deck}),
             step([22], files={PIER: "D", HULL: "A"},
                  gone={one: PIER for one in deck},
                  new={one: HULL for one in hull}, renamed=[[PIER, HULL]])],
            {}, {}, {one: "pass" for one in hull}, ({}, {HULL: "1 b"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(PIER, "added")], 22: [ren(PIER, HULL)]})
        self.assertEqual((verdict, missing, undeclared),
                         ("PASS", [], []))

    def test_b4_rename_in_one_step_and_drop_in_the_next(self):
        beacon = BEACON + "::Buoy.test_ring", BEACON + "::Buoy.test_light"
        facts = sprint(
            [step([21], files={BUOY: "D", BEACON: "A"},
                  gone={RING: BUOY, LIGHT: BUOY},
                  new={one: BEACON for one in beacon}, renamed=[[BUOY, BEACON]]),
             step([22], files={BEACON: "D"},
                  gone={one: BEACON for one in beacon})],
            {}, {RING: "pass", LIGHT: "pass"}, {},
            ({BUOY: "1 a"}, {}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [ren(BUOY, BEACON)], 22: [row(BEACON, "dropped")]})
        self.assertEqual((verdict, missing, undeclared), ("PASS", [], []))

    def test_b7_drop_and_add_again_with_other_content(self):
        facts = sprint(
            [step([21], files={BUOY: "D"}, gone={RING: BUOY, LIGHT: BUOY}),
             step([22], files={BUOY: "A"}, new={RING: BUOY, LIGHT: BUOY})],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass", LIGHT: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(BUOY, "dropped")], 22: [row(BUOY, "added")]})
        self.assertEqual((verdict, missing, undeclared), ("PASS", [], []))

    def test_b19_a_file_dropped_and_re_added_keeps_its_loss_declared(self):
        """The drop declared the loss; the file that came back is a new file's row."""
        facts = sprint(
            [step([21], files={BUOY: "D"}, gone={RING: BUOY, LIGHT: BUOY}),
             step([22], files={BUOY: "A"}, new={RING: BUOY})],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(BUOY, "dropped")], 22: [row(BUOY, "added")]})
        self.assertEqual((verdict, missing, undeclared), ("PASS", [], []))

    def test_one_rename_cannot_have_two_destinations(self):
        beacon = {one: BEACON for one in (BEACON + "::Buoy.test_ring",
                                          BEACON + "::Buoy.test_light")}
        pier = {one: PIER for one in (PIER + "::Buoy.test_ring",
                                      PIER + "::Buoy.test_light")}
        facts = sprint(
            [step([21], files={BUOY: "D", BEACON: "A", PIER: "A"},
                  gone={RING: BUOY, LIGHT: BUOY},
                  new={**beacon, **pier}, renamed=[[BUOY, BEACON]])],
            {}, {RING: "pass", LIGHT: "pass"},
            {one: "pass" for one in list(beacon) + list(pier)},
            ({BUOY: "1 a"}, {BEACON: "1 a", PIER: "1 a"}))
        verdict, reason, missing, _u = judge(facts, {21: [ren(BUOY, BEACON),
                                                          ren(BUOY, PIER)]})
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertIn(BUOY, missing)


class Duplicates(unittest.TestCase):
    """The tool itself: a move's two sides are unique within its step."""

    @classmethod
    def setUpClass(cls):
        cls.repo = lib.Repo()

    @classmethod
    def tearDownClass(cls):
        cls.repo.close()

    def test_a_moved_ids_item_is_changed_not_added(self):
        """The display of a move: the id on the new side is `changed`."""
        base = lib.base_files()[BUOY]
        line = Line(self.repo).pr(21, {BUOY: None, BEACON: base},
                                  [ren(BUOY, BEACON)])
        self.repo.flush()
        out = Scene(line).go()
        self.assertEqual(out.data["items"].get(BEACON + "::Buoy.test_light"),
                         "changed", str(out))

    def test_one_rename_cannot_have_two_destinations_end_to_end(self):
        base = lib.base_files()[BUOY]
        line = Line(self.repo).pr(21, {BUOY: None, BEACON: base, PIER: base},
                                  [ren(BUOY, BEACON), ren(BUOY, PIER)])
        self.repo.flush()
        out = Scene(line).go()
        self.assertEqual((out.verdict, out.reason), (FAIL, "declared_change_missing"))
        self.assertIn(BUOY, out.data["missing_declared"])

    def test_a_moved_edit_needs_a_changed_row_for_its_destination(self):
        beacon = {one: BEACON for one in (BEACON + "::Buoy.test_ring",
                                          BEACON + "::Buoy.test_light")}
        weak = sprint(
            [step([21], files={BUOY: "D", BEACON: "A"},
                  gone={RING: BUOY, LIGHT: BUOY}, new=beacon)],
            {}, {RING: "pass", LIGHT: "pass"}, {one: "pass" for one in beacon},
            ({BUOY: "1 a"}, {BEACON: "1 b"}))
        verdict, reason, _m, undeclared = judge(weak, {21: [ren(BUOY, BEACON)]})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertIn(BEACON, undeclared)
        told = sprint(
            [step([21], files={BUOY: "D", BEACON: "A"},
                  gone={RING: BUOY, LIGHT: BUOY}, new=beacon)],
            {}, {RING: "pass", LIGHT: "pass"}, {one: "pass" for one in beacon},
            ({BUOY: "1 a"}, {BEACON: "1 b"}))
        verdict, _reason, missing, undeclared = judge(
            told, {21: [ren(BUOY, BEACON), row(BEACON, "changed")]})
        self.assertEqual((verdict, missing, undeclared), ("PASS", [], []))


class Rows(unittest.TestCase):
    """The rows themselves: false rows, skips, a copy, an id no tree held."""

    def test_a3_a_changed_row_for_an_id_that_never_existed(self):
        ghost = BUOY + "::Buoy.test_ghost"
        facts = sprint(
            [step([21], files={BUOY: "M"},
                  changed_ids={BUOY: {"before": [RING, LIGHT],
                                      "after": [RING, LIGHT]}})],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass", LIGHT: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, reason, missing, _u = judge(facts, {21: [
            row(BUOY, "changed"), row(ghost, "changed")]})
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertIn(ghost, missing)

    def test_a_file_row_never_covers_a_skip(self):
        facts = sprint(
            [step([21], files={BUOY: "M"})], {},
            {RING: "pass", LIGHT: "pass"}, {RING: "pass", LIGHT: "skipped"},
            ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, reason, _m, undeclared = judge(facts, {21: [
            row(BUOY, "changed"), row(BUOY, "newly_skipped")]})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertEqual(undeclared, [LIGHT])

    def test_a_copy_declared_as_a_move_is_a_false_row(self):
        beacon = {one: BEACON for one in (BEACON + "::Buoy.test_ring",
                                          BEACON + "::Buoy.test_light")}
        facts = sprint(
            [step([21], files={BUOY: "M", BEACON: "A"}, new=beacon)],
            {}, {RING: "pass", LIGHT: "pass"},
            {RING: "pass", LIGHT: "pass", **{one: "pass" for one in beacon}},
            ({BUOY: "1 a"}, {BUOY: "1 b", BEACON: "1 a"}))
        verdict, reason, missing, _u = judge(facts, {21: [
            row(BUOY, "changed"), ren(BUOY, BEACON)]})
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertIn(BUOY, missing)

    def test_a_step_may_drop_what_an_earlier_one_added(self):
        deck = PIER + "::Pier.test_a"
        facts = sprint(
            [step([21], files={PIER: "A"}, new={deck: PIER}),
             step([22], files={PIER: "D"}, gone={deck: PIER})],
            {}, {}, {}, ({}, {}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(PIER, "added")], 22: [row(PIER, "dropped")]})
        self.assertEqual((verdict, missing, undeclared),
                         ("NO OUTPUT CHANGE", [], []))

    def test_two_steps_that_cancel_need_nothing(self):
        facts = sprint(
            [step([21], files={BUOY: "M"}), step([22], files={BUOY: "M"})],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass", LIGHT: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 a"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(BUOY, "changed")], 22: [row(BUOY, "changed")]})
        self.assertEqual((verdict, missing, undeclared),
                         ("NO OUTPUT CHANGE", [], []))

    def test_a_skip_that_ends_needs_no_second_row(self):
        facts = sprint(
            [step([21], files={BUOY: "M"}), step([22], files={BUOY: "M"})],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass", LIGHT: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 a"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(BUOY, "changed"), row(LIGHT, "newly_skipped")],
            22: [row(BUOY, "changed")]})
        self.assertEqual((verdict, missing, undeclared),
                         ("NO OUTPUT CHANGE", [], []))

    def test_a_step_may_change_what_an_earlier_one_added(self):
        kept, gone = PIER + "::Pier.test_a", PIER + "::Pier.test_b"
        facts = sprint(
            [step([21], files={PIER: "A"}, new={kept: PIER, gone: PIER}),
             step([22], files={PIER: "M"}, gone={gone: PIER})],
            {}, {}, {kept: "pass"}, ({}, {PIER: "2 p"}))
        verdict, _reason, missing, undeclared = judge(facts, {
            21: [row(PIER, "added")],
            22: [row(PIER, "changed"), row(gone, "dropped")]})
        self.assertEqual((verdict, missing, undeclared), ("PASS", [], []))

    def test_an_id_dropped_by_a_later_step_is_declared_there(self):
        kept, gone = PIER + "::Pier.test_a", PIER + "::Pier.test_b"
        facts = sprint(
            [step([21], files={PIER: "A"}, new={kept: PIER, gone: PIER}),
             step([22], files={PIER: "M"}, gone={gone: PIER})],
            {}, {kept: "pass"}, {kept: "pass"}, ({}, {PIER: "2 p"}),
            ids=([kept, gone], [kept]))
        verdict, _reason, _m, undeclared = judge(facts, {
            21: [row(PIER, "added")], 22: [row(PIER, "changed")]})
        self.assertEqual((verdict, undeclared), (FAIL, [gone]))


class StepFactsPure(unittest.TestCase):
    """Facts a step holds, and the table's own sentences, on hand-made data."""

    def test_a_changed_module_a_class_inherits_from_makes_its_id_changed(self):
        shared, hull = "lib/harbor/tests/shared.py", HULL
        one = HULL + "::Hull.test_dry"
        facts = sprint(
            [step([21], files={shared: "M"}, modules={hull: [shared]})],
            {}, {one: "pass"}, {one: "pass"},
            ({shared: "1 a", hull: "1 b"}, {shared: "1 c", hull: "1 b"}))
        verdict, reason, missing, undeclared = judge(facts, {
            21: [row(shared, "changed"), row(one, "changed")]})
        self.assertEqual((verdict, missing, undeclared),
                         ("PASS", [], []))

    def test_a_changed_row_for_an_unrelated_id_is_still_false(self):
        shared, hull = "lib/harbor/tests/shared.py", HULL
        one = HULL + "::Hull.test_dry"
        facts = sprint(
            [step([21], files={shared: "M"})], {},
            {one: "pass"}, {one: "pass"},
            ({shared: "1 a", hull: "1 b"}, {shared: "1 c", hull: "1 b"}))
        verdict, reason, missing, _u = judge(facts, {
            21: [row(shared, "changed"), row(one, "changed")]})
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertEqual(missing, [one])

    def test_an_output_row_is_about_the_result_not_the_step(self):
        facts = sprint([step([21])], {}, {}, {}, ({}, {}), outputs=("replay/r1.json",))
        verdict, reason, missing, _u = judge(facts, {
            21: [row("replay/r1.json", "changed")]}, outputs=("replay/r1.json",))
        self.assertEqual((verdict, reason), (FAIL, "declared_change_missing"))
        self.assertEqual(missing, ["replay/r1.json"])

    def test_a_dropped_row_for_an_id_that_was_not_there_is_false(self):
        """Red: a ghost id declared dropped is believed."""
        ghost = BUOY + "::Buoy.test_ghost"
        facts = sprint([step([21], files={BUOY: "M"})], {}, {}, {},
                       ({BUOY: "1 a"}, {BUOY: "1 b"}))
        self.assertEqual(judge(facts, {21: [row(BUOY, "changed"), row(ghost, "dropped")]})[2],
                         [ghost])

    def test_a_newly_skipped_row_for_a_test_that_passes_is_false(self):
        """Red: a standing excuse is written for a skip that never happens."""
        facts = sprint([step([21], files={BUOY: "M"})], {},
                       {RING: "pass", LIGHT: "pass"}, {RING: "pass", LIGHT: "pass"},
                       ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, _reason, missing, _u = judge(facts, {
            21: [row(BUOY, "changed"), row(LIGHT, "newly_skipped")]})
        self.assertEqual((verdict, missing), (FAIL, [LIGHT]))

    def test_a_changed_file_and_no_row_is_uncovered(self):
        """Red: an undeclared step change disappears before the net view."""
        facts = sprint([step([21], files={BUOY: "M"})], {}, {}, {},
                       ({BUOY: "1 a"}, {BUOY: "1 b"}))
        verdict, reason, _m, undeclared = judge(facts, {21: []})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertIn(BUOY, undeclared)

    def test_a_file_that_is_not_readable_python_has_no_ids(self):
        self.assertEqual(ab_ids.test_ids("import unittest\n\0class A: pass\n",
                                         "x/tests/test_a.py"), [])
        self.assertEqual(ab_ids.test_ids(b"\x89PNG\0\xff".decode("latin-1"),
                                         "x/tests/test_b.py"), [])
def _random_case(rng):
    """2 to 5 pull requests of real changes; the rows are what `declare` writes."""
    files = dict(lib.base_files())
    owners = {BUOY: ("Buoy", ["test_ring", "test_light"]),
              QUAY: ("Quay", ["test_moor", "test_cast", "test_fog"]),
              ROPE: ("Rope", ["test_knot"])}
    made, count = [], int(rng.randint(2, 5))
    for number in range(21, 21 + count):
        changes = {}
        for _ in range(int(rng.randint(1, 2))):
            candidates = sorted(p for p in files if p.startswith("lib/harbor/tests/test_"))
            what = rng.choice(("edit", "edit", "add", "drop", "move", "data"))
            if what == "edit" and candidates:
                path = rng.choice(candidates)
                owner, names = owners.get(path, ("Edit%d" % number, ["test_%d" % number]))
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
                changes[rng.choice(candidates)] = None
            elif what == "move" and candidates:
                path = rng.choice(candidates)
                target = "lib/harbor/tests/test_m%d.py" % number
                changes[path] = None
                changes[target] = files[path]
                owners[target] = owners.get(path, ("M%d" % number, ["test_%d" % number]))
            else:
                changes[lib.CHART] = b"spot,depth\nnorth,%d\n" % (number % 9 + 2)
        for path, data in changes.items():
            if data is None:
                files.pop(path, None)
            else:
                files[path] = data
        made.append((number, changes))
    return made


def _ids_of(tree):
    found = {}
    for path, (_mode, data) in tree.items():
        if ab_git.is_test_py(path):
            found[path] = ab_ids.analyse(data.decode("utf-8", "replace"), path,
                                         load=_tree_loader(tree))
    return found


def _tree_loader(tree):
    def load(path):
        entry = tree.get(path)
        return None if entry is None else entry[1].decode("utf-8", "replace")
    return load


def _rows_from(before, after):
    """The rows `declare` would write for one step, from its two trees."""
    rows_out, renamed = [], []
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
    flat_before = {one for found in ids_before.values() for one in found[0]}
    flat_after = {one for found in ids_after.values() for one in found[0]}
    gone, came = flat_before - flat_after, flat_after - flat_before
    for old, new in renamed:
        rows_out.append({"from": old, "to": new, "kind": "renamed"})
        for one in sorted(gone):
            if one.split("::", 1)[0] == old:
                method = one.split("::", 1)[1]
                if new + "::" + method in came:
                    rows_out.append({"test": "%s::%s" % (new, method), "kind": "added"})
    in_scope = {path for path in set(before) | set(after)
                if "/tests/" in path or path.startswith("tests/")}
    for path in sorted(in_scope):
        if path in moved_from or path in moved_to:
            continue
        if path in before and path not in after:
            rows_out.append({"test": path, "kind": "dropped"})
        elif path in after and path not in before:
            rows_out.append({"test": path, "kind": "added"})
        elif before.get(path) != after.get(path):
            rows_out.append({"test": path, "kind": "changed"})
    for one in sorted(gone):
        if one.split("::", 1)[0] not in moved_from:
            rows_out.append({"test": one, "kind": "dropped"})
    for one in sorted(came):
        if one.split("::", 1)[0] not in moved_to:
            rows_out.append({"test": one, "kind": "added"})
    return rows_out


def _flat(tree):
    return {path: "%s %s" % (mode, hashlib.sha1(data).hexdigest())
            for path, (mode, data) in tree.items()}


def _side_reader(by_id):
    def read(path, blobs):
        tree = by_id[id(blobs)]
        return ab_ids.analyse(tree[path][1].decode("utf-8", "replace"), path,
                              load=_tree_loader(tree))
    return read


def _in_memory(seed, cases=None):
    """(cases, rows, facts) of one random sprint; the facts are `step_facts`'s own."""
    if cases is None:
        cases = _random_case(random.Random(seed))
    tree = {path: ("100644", data) for path, data in lib.base_files().items()}
    base = dict(tree)
    steps, rows_of = [], {}
    before_ids = {one: "pass" for found in _ids_of(tree).values() for one in found[0]}
    for number, changes in cases:
        before = dict(tree)
        for path, data in changes.items():
            if data is None:
                tree.pop(path, None)
            else:
                tree[path] = ("100644", data)
        flat_before, flat_after = _flat(before), _flat(tree)
        steps.append(ab_git.step_facts(
            flat_before, flat_after,
            _side_reader({id(flat_before): before, id(flat_after): tree}),
            "m%d" % number, "m%d" % (number - 1), [number]))
        rows_of[number] = _rows_from(before, tree)
    after_ids = {one: "pass" for found in _ids_of(tree).values() for one in found[0]}
    facts = {"steps": steps,
             "runs": {"reference": {"tests": before_ids, "files": _flat(base)},
                      "repeat": {"tests": before_ids, "files": _flat(base)},
                      "candidate": {"tests": after_ids, "files": _flat(tree)}},
             "git": {"ids": {"base": {"all": sorted(before_ids)},
                             "head": {"all": sorted(after_ids)}},
                     "commits": ["m%d" % n for n, _c in reversed(cases)] + ["base"]},
             "tests_files": {"base": _flat(base), "head": _flat(tree)}}
    return cases, rows_of, facts


class RandomChains(unittest.TestCase):
    """The random test's chains: rename then lose, move then delete (B1's shapes)."""

    def chain(self, seed):
        """(cases, kind) of one chain scene; seed 21 is the rename-then-loss one."""
        if seed % 2:
            cases = [(21, {BUOY: source("Buoy", "test_ring", "test_lamp")}),
                     (22, {BUOY: source("Buoy", "test_ring")})]
            return cases, BUOY + "::Buoy.test_lamp"
        cases = [(21, {BUOY: None, BEACON: lib.base_files()[BUOY]}),
                 (22, {BEACON: None})]
        return cases, BEACON + "::Buoy.test_light"

    def test_the_chain_is_a_pass_with_declare_and_a_fail_without_its_row(self):
        for seed in (21, 22):
            with self.subTest(seed):
                cases, lost = self.chain(seed)
                _c, rows_of, facts = _in_memory(seed, cases)
                verdict, _reason, _m, undeclared = judge(facts, rows_of)
                self.assertEqual((verdict, undeclared), ("PASS", []))
                spoiled = {k: list(v) for k, v in rows_of.items()}
                if seed % 2:
                    for number in sorted(spoiled):
                        spoiled[number] = [one for one in spoiled[number]
                                           if (one.get("test") or one.get("from")) != lost]
                else:
                    spoiled[22] = []
                verdict, _reason, _m, undeclared = judge(facts, spoiled)
                self.assertEqual(verdict, FAIL)
                self.assertIn(lost, undeclared)


class RandomSeeds(unittest.TestCase):
    """Honest work never fails; a lost row or a loss under another name never passes."""

    SEEDS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)
    built = {}

    def honest(self, seed):
        if seed not in RandomSeeds.built:
            RandomSeeds.built[seed] = _in_memory(seed)
        return RandomSeeds.built[seed]

    def test_a_honest_sprint_never_fails(self):
        for seed in self.SEEDS:
            with self.subTest(seed):
                _c, rows_of, facts = self.honest(seed)
                verdict, reason, missing, undeclared = judge(facts, rows_of)
                self.assertNotEqual(verdict, FAIL, "%d: %s %s %s"
                                    % (seed, reason, missing, undeclared))

    @staticmethod
    def essential(row_, rows_):
        test = row_.get("test") or ""
        if row_.get("kind") != "dropped" or "::" not in test:
            return True
        path = test.split("::", 1)[0]
        for other in rows_:
            if other.get("test") == path and other.get("kind") == "dropped":
                return False
            if other.get("kind") == "renamed" and other.get("from") == path:
                return False
        return True

    def test_one_removed_row_never_passes_while_its_item_moved(self):
        tried = 0
        for seed in self.SEEDS:
            _c, rows_of, facts = self.honest(seed)
            _v, _r, _m, _u = judge(facts, rows_of)
            wins = sprint_ab.compare_arms(facts["runs"]["reference"],
                                          facts["runs"]["candidate"])
            declared = ab_table.Declared(dict(facts), wins, [])
            spoiled, name = None, None
            for number in sorted(rows_of):
                for position, one in enumerate(rows_of[number]):
                    item = one.get("test") or one.get("from")
                    if item in declared.moved \
                            and self.essential(one, rows_of[number]):
                        spoiled = {k: [dict(r) for r in v] for k, v in rows_of.items()}
                        spoiled[number] = [r for i, r in enumerate(spoiled[number])
                                           if i != position]
                        name = item
                        break
                if spoiled is not None:
                    break
            self.assertIsNotNone(spoiled, "seed %d: no essential row moved" % seed)
            verdict, _r, _m, _u = judge(facts, spoiled)
            self.assertEqual(verdict, FAIL, "seed %d, %s: a lost row still passed"
                             % (seed, name))
            tried += 1
            if tried >= 6:
                break
        self.assertGreaterEqual(tried, 4, "the removed-row case was barely tried")

    def test_a_lost_test_put_under_another_name_never_passes(self):
        tried = 0
        for seed in self.SEEDS:
            _c, rows_of, facts = self.honest(seed)
            wins = sprint_ab.compare_arms(facts["runs"]["reference"],
                                          facts["runs"]["candidate"])
            declared = ab_table.Declared(dict(facts), wins, [])
            spoiled, name = None, None
            for number in sorted(rows_of):
                for position, one in enumerate(rows_of[number]):
                    test = one.get("test") or ""
                    if one.get("kind") != "dropped" or "::" not in test \
                            or test not in declared.moved \
                            or not self.essential(one, rows_of[number]):
                        continue
                    path = test.split("::", 1)[0]
                    others = sorted(item for item in declared.base_ids
                                    if item.startswith(path + "::") and item != test)
                    spoiled = {k: [dict(r) for r in v] for k, v in rows_of.items()}
                    if others:
                        spoiled[number][position] = {"from": test, "to": others[0],
                                                     "kind": "renamed"}
                    else:
                        later = sorted(k for k in rows_of if k > number)
                        if not later:
                            spoiled = None
                            continue
                        spoiled[later[-1]].append(spoiled[number].pop(position))
                    name = test
                    break
                if spoiled is not None:
                    break
            if spoiled is None:
                continue
            verdict, reason, _m, _u = judge(facts, spoiled)
            self.assertEqual(verdict, FAIL, "seed %d, %s: believed (%s)"
                             % (seed, name, reason))
            tried += 1
            if tried >= 6:
                break
        self.assertGreaterEqual(tried, 2, "the lost-test case was barely tried")
_SHOP = []


def shop_repo():
    """One repository for every class that only reads git; closed at the end."""
    if not _SHOP:
        _SHOP.append(lib.Repo())
    return _SHOP[0]


def tearDownModule():
    while _SHOP:
        _SHOP.pop().close()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = shop_repo()

    @classmethod
    def tearDownClass(cls):
        pass

    def scene(self, *steps, files=None):
        line = Line(self.repo, files)
        number = 21
        for change, declared in steps:
            line.pr(number, change, list(declared))
            number += 1
        self.repo.flush()
        return Scene(line)


class Ownership(Base):
    """Ruling 2: a merge owns what its second parent reaches and its first does not.

    Read from the facts (`attribution`); compare turns an unattributed commit
    into NOT_MEASURED `unattributed_commit`, which the acceptance files show.
    """

    def facts(self, line):
        repo = self.repo
        prs = [{"number": one["number"],
                "merge_commit_sha": repo.shas[one["merge"]],
                "head": {"sha": repo.shas[one["head"]]}} for one in line.prs]
        return ab_git.facts(str(repo.path), repo.shas[line.base], repo.shas[line.head],
                            prs, main_ref=repo.shas[line.base])

    def test_a_merge_no_pull_request_names_is_unattributed(self):
        shop = self.repo
        root = lib.Line(shop).base
        side = shop.commit({**shop.trees[root], BUOY: buoy("test_ring")}, root)
        merge = shop.commit(dict(shop.trees[side]), root, side)
        shop.flush()
        prs = []
        facts = ab_git.facts(str(shop.path), shop.shas[root], shop.shas[merge], prs,
                             main_ref=shop.shas[root])
        self.assertEqual(facts["attribution"][shop.shas[merge]]["kind"],
                         "unattributed")

    def test_a_direct_push_before_a_pull_request_is_unattributed(self):
        line = Line(self.repo)
        line.push({lib.SOURCE: b"LEVEL = 7\n"})
        line.pr(21, {BUOY: buoy("test_ring")}, [row(BUOY, "changed")])
        self.repo.flush()
        kinds = {row["kind"] for row in self.facts(line)["attribution"].values()}
        self.assertIn("unattributed", kinds)

    def test_a_squash_merge_is_unattributed(self):
        line = Line(self.repo)
        line.pr(21, {lib.SOURCE: b"LEVEL = 5\n"})
        line.push({lib.SOURCE: b"LEVEL = 5\n"})
        line.pr(22, {BUOY: buoy("test_ring")}, [row(BUOY, "changed")])
        self.repo.flush()
        kinds = {row["kind"] for row in self.facts(line)["attribution"].values()}
        self.assertIn("unattributed", kinds)


class Store(Base):
    """The store under another sprint name, and a waived PASS stored as said."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        waived = Line(cls.repo).pr(21, {BUOY: buoy("test_ring")})
        quiet = Line(cls.repo).pr(21, {lib.SOURCE: b"LEVEL = 3"})
        cls.repo.flush()
        cls.scenes = {"waived": Scene(waived).waive(BUOY, BUOY + "::Buoy.test_light"),
                      "quiet": Scene(quiet)}
        cls.running = {name: cls.repo.pool.submit(one.go)
                       for name, one in cls.scenes.items()}

    def test_a_waived_undeclared_pass_is_stored(self):
        """The owner's waiver makes compare say PASS; the store must not refuse it."""
        one = self.scenes["waived"]
        self.assertEqual(self.running["waived"].result().verdict, "PASS")
        answer = one.store(self.repo.database(), "V-1")
        self.assertEqual((answer.exit, answer.data.get("stored")), (0, True), str(answer))

    def test_a_sprint_name_that_is_not_the_records_is_refused(self):
        one = self.scenes["quiet"]
        self.running["quiet"].result()
        database = self.repo.database()
        self.assertEqual(one.store(database, "V-1").exit, 0)
        answer = one.store(database, "V-2", "--sprint", "other")
        self.assertEqual(answer.exit, 2)


class Manifests(Base):
    """Ruling 4: the manifest's suites against the head's baseline."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        repo = cls.repo
        brought = Line(repo, files={MANIFEST: None})
        suites = ["lib/harbor/tests", "tools/tests", "neo/tests"]
        brought.pr(21, {MANIFEST: lib.manifest(suites=suites),
                        "neo/tests/test_n.py": source("N", "test_a")},
                   [row("neo/tests/test_n.py", "added")])
        new = "extras/tests/test_flag.py"
        silent = Line(repo).pr(21, {new: source("Flag", "test_wave")},
                               [row(new, "added")])
        repaired = Line(repo, base=silent.head)
        repaired.pr(22, {MANIFEST: lib.manifest(
            suites=["lib/harbor/tests", "tools/tests", "extras/tests"])})
        dropped = Line(repo).pr(21, {ROPE: None}, [row(ROPE, "dropped")])
        after = Line(repo, base=dropped.head)
        after.pr(22, {BUOY: buoy("test_ring", "test_light")}, [row(BUOY, "changed")])
        repo.flush()
        cls.scenes = {"brought": Scene(brought), "m1": Scene(silent),
                      "m3": Scene(repaired, sprint="tide-2"),
                      "m6": Scene(after, sprint="tide-2")}
        cls.running = {name: repo.pool.submit(one.go)
                       for name, one in cls.scenes.items()}

    def out(self, name):
        return self.running[name].result()

    def test_a_manifest_brought_with_a_new_suite_is_good(self):
        out = self.out("brought")
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"))

    def test_m1_a_new_suite_the_manifest_does_not_name_gives_no_verdict(self):
        out = self.out("m1")
        self.assertEqual((out.verdict, out.reason), ("NOT_MEASURED",
                                                     "manifest_incomplete"))

    def test_m3_the_next_sprint_that_repairs_the_manifest_is_good(self):
        out = self.out("m3")
        self.assertIn(out.verdict, ("PASS", "NO OUTPUT CHANGE"), str(out))

    def test_m6_the_next_sprint_after_a_dropped_suite_is_good(self):
        out = self.out("m6")
        self.assertEqual((out.verdict, out.reason), ("PASS", "declared_changes_present"))


class OldTrees(unittest.TestCase):
    """The ids and the modules come from the tree in question, never the folder."""

    @classmethod
    def setUpClass(cls):
        cls.repo = shop_repo()
        shared = "lib/harbor/tests/shared.py"
        hull = "lib/harbor/tests/test_hull.py"
        older = (b"class Shared(object):\n    def test_dry(self): pass\n")
        newer = (b"class Shared(object):\n    def test_dry(self): pass\n"
                 b"    def test_extra(self): pass\n")
        hull_text = (b"import unittest\nfrom shared import Shared\n"
                     b"class Hull(Shared, unittest.TestCase):\n"
                     b"    def test_paint(self): pass\n")
        line = lib.Line(cls.repo, files={shared: older, hull: hull_text})
        step_commit = line.step(21, {shared: newer})
        line.pr(21, {}, head=step_commit)
        cls.repo.flush()
        cls.base, cls.head = line.base, line.head
        cls.prs = [{"number": 21, "merge_commit_sha": cls.repo.shas[line.head],
                    "head": {"sha": cls.repo.shas[step_commit]}}]
        cls.shared = shared
        cls.hull = hull
        # the working folder now holds the head's mixin, as a checkout would
        cls.repo.git("checkout", "-f", cls.repo.shas[cls.head])

    @classmethod
    def tearDownClass(cls):
        pass

    def facts(self):
        return ab_git.facts(str(self.repo.path), self.repo.shas[self.base],
                            self.repo.shas[self.head], self.prs,
                            main_ref=self.repo.shas[self.base])

    def test_the_new_id_is_read_from_the_old_tree_not_the_working_folder(self):
        step, = self.facts()["steps"]
        wanted = self.hull + "::Hull.test_extra"
        self.assertIn(wanted, step["new"])
        self.assertEqual(step["gone"], {})
        self.assertNotIn(wanted, set(self.facts()["ids"]["base"].get(self.hull) or []))
        self.assertIn(wanted, self.facts()["ids"]["head"][self.hull])

    def test_a_mixin_is_named_as_the_module_its_class_inherits_from(self):
        step, = self.facts()["steps"]
        self.assertIn(self.shared, step["modules"].get(self.hull, []))


class Ids(Base):
    """Ruling 3: the ids of a tree are what unittest collects, read with `ast`."""

    def test_the_reader_and_count_tests_agree_on_this_tree(self):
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
        self.assertEqual(sorted(real - mine)[:5], [],
                         "count_tests sees ids the tool does not")
        # count_tests does not read a TestCase that only has runTest; unittest does,
        # and `Discovery` below proves ab_ids equals unittest's own discovery.
        extra = {one for one in mine - real
                 if one.split("::", 1)[-1].endswith("_Inner.runTest")}
        self.assertEqual(sorted((mine - real) - extra)[:5], [],
                         "the tool invents ids")
        self.assertEqual(sorted(extra), sorted(one for one in mine
                                               if one.endswith("_Inner.runTest")))


if __name__ == "__main__":
    unittest.main()


class Discovery(unittest.TestCase):
    """The ids ab_ids reads equal what unittest's own discovery finds, both ways."""

    def test_zero_difference_to_unittest_discovery_on_this_tree(self):
        """Red: a case unittest would run (a runTest, a source-folder base) is unseen."""
        repo = _HERE.parents[1].resolve()
        suites = json.loads((repo / MANIFEST).read_text(encoding="utf-8"))["suites"]
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        loader = unittest.TestLoader()
        found = set()

        def walk(suite):
            for one in suite:
                if isinstance(one, unittest.TestSuite):
                    walk(one)
                    continue
                module = sys.modules.get(type(one).__module__)
                path = getattr(module, "__file__", None)
                if not path:
                    continue
                relative = Path(path).resolve().relative_to(repo).as_posix()
                found.add("%s::%s.%s" % (relative, type(one).__name__,
                                         one._testMethodName))
        for suite in suites:
            walk(loader.discover(str(repo / suite), top_level_dir=str(repo / suite)))
        tree = _flat_tree(repo)
        mine = set()
        for path in sorted(tree):
            mine |= set(ab_ids.analyse(tree[path][1].decode("utf-8", "replace"),
                                       path, load=_tree_loader(tree))[0])
        self.assertEqual(sorted(found - mine), [], "unittest runs ids the tool never saw")
        self.assertEqual(sorted(mine - found), [], "the tool invents ids")
        self.assertEqual(len(found), len(mine))


def _flat_tree(repo):
    """Every Python file under a tests folder, as (mode, bytes), for the loader."""
    out = {}
    for path in repo.rglob("*.py"):
        relative = path.relative_to(repo).as_posix()
        if ab_git.in_test_scope(relative):
            out[relative] = ("100644", path.read_bytes())
    return out


class Unseen(unittest.TestCase):
    """An id the result files hold and no tree reader sees needs a row of its own."""

    def facts(self, rows):
        ghost = BUOY + "::Ghost.test_ghost"
        trees = sprint([step([21], files={BUOY: "M"})], {}, {}, {ghost: "pass"},
                       ({BUOY: "1 a"}, {BUOY: "1 b"}), ids=([], []))
        return trees, ghost

    def test_an_unseen_id_with_no_row_is_undeclared(self):
        facts, ghost = self.facts({})
        verdict, reason, _m, undeclared = judge(facts, {21: [row(BUOY, "changed")]})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertEqual(undeclared, [ghost])

    def test_an_unseen_id_with_an_added_row_on_a_touched_file_is_good(self):
        facts, ghost = self.facts({})
        verdict, _reason, missing, undeclared = judge(
            facts, {21: [row(BUOY, "changed"), row(ghost, "added")]})
        self.assertEqual((verdict, missing, undeclared), ("PASS", [], []))


_ORIGINAL_RESULTS = lib.results
NL = bytes([10])


def _marked_results(tree):
    """The run as the lib reads it, plus `#@ Class.test[=result]` and `#- Class.test`."""
    import re as _re
    out = _ORIGINAL_RESULTS(tree)
    for path, (_mode, data) in tree.items():
        if not path.endswith(".py"):
            continue
        text = data.decode("utf-8", "replace")
        for mark in _re.findall(r"^#@ (\S+)", text, _re.M):
            name, _sep, result = mark.partition("=")
            out["%s::%s" % (path, name)] = result or "pass"
        for name in _re.findall(r"^#- (\S+)", text, _re.M):
            out.pop("%s::%s" % (path, name), None)
    return out


class ReadAndIntake(Base):
    """B1 lost in the run, B2 a row for the wrong step, B4 a waiver, C an intake."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._old_results = _ORIGINAL_RESULTS
        lib.results = _marked_results
        repo = cls.repo
        base = lib.base_files()[BUOY]
        cls.scenes = {}
        loadt = NL + b"def load_tests(l, t, p): return t" + NL + b"#- Buoy.test_light" + NL
        cls.scenes["b1_load_tests"] = Scene(Line(repo).pr(
            21, {BUOY: base + loadt}, [row(BUOY, "changed")]))
        def sub(extra):
            head = ("import unittest" + chr(10) + "class Buoy(unittest.TestCase):" + chr(10)
                    + "    def test_ring(self): pass" + chr(10)
                    + "    def test_light(self): pass" + chr(10)
                    + "class Sub(Buoy, unittest.TestCase):" + chr(10)
                    + "    def test_own(self): pass" + chr(10))
            return (head + extra).encode()
        none = "    test_light = None" + chr(10) + "#- Sub.test_light" + chr(10)
        cls.scenes["b1_subclass_none"] = Scene(Line(repo, {BUOY: sub("")}).pr(
            21, {BUOY: sub(none)}, [row(BUOY, "changed")]))
        cls.scenes["b1_subclass_none_dropped"] = Scene(Line(repo, {BUOY: sub("")}).pr(
            21, {BUOY: sub(none)},
            [row(BUOY, "changed"), row(BUOY + "::Sub.test_light", "dropped")]))
        l = Line(repo)
        h1 = l.step(21, {BUOY: source("Buoy", "test_ring", "test_lamp")},
                    [row(BUOY, "changed"), ren(LIGHT, BUOY + "::Buoy.test_lamp")])
        m1 = repo.commit(l.tree(h1), l.head, h1)
        h2 = repo.commit({**repo.trees[m1], BUOY: source("Buoy", "test_ring"),
                          lib.DECLARED % 22: json.dumps([row(BUOY, "changed")]).encode()}, m1)
        m = repo.commit(repo.trees[h2], l.head, h2)
        l.head = m
        l.prs += [{"number": 21, "head": h1, "merge": m1, "open": False},
                  {"number": 22, "head": h2, "merge": m, "open": False}]
        cls.scenes["b2_wrong_step"] = Scene(l)
        cls.scenes["d2_waived_edit"] = Scene(Line(repo).pr(
            21, {BUOY: None, BEACON: source("Buoy", "test_ring", note="edited")},
            [ren(BUOY, BEACON)])).waive(LIGHT)
        u = Line(repo, {BEACON: source("Bea", "test_a") + NL + b"#@ Bea.test_dyn" + NL})
        u.pr(21, {BEACON: source("Bea", "test_a")}, [row(BEACON, "changed")])
        u.pr(22, {ROPE: source("Rope", "test_knot", note="7")},
             [row(ROPE, "changed"), row(BEACON + "::Bea.test_dyn", "dropped")])
        cls.scenes["u1_late_run_row"] = Scene(u)
        two = ("class Two(unittest.TestCase):" + chr(10)).encode()
        cls.scenes["f6_swapped"] = Scene(Line(repo, {BUOY: base + two + b"    def test_x(self): pass" + NL}).pr(
            21, {BUOY: None, BEACON: base + two + b"    def test_y(self): pass" + NL},
            [ren(BUOY, BEACON), row(BEACON, "changed")]))
        line = Line(repo)
        main = repo.commit({**line.tree(), "wf.yml": b"x"}, line.base)
        line.pr(21, {BUOY: source("Buoy", "test_ring")},
                [row(BUOY, "changed"), row(LIGHT, "dropped")])
        clean = {**line.tree(), "wf.yml": b"x"}
        good = repo.commit(clean, line.head, main)
        cls.scenes["intake_good"] = cls.intake(repo, line, good, main)
        bad = repo.commit({**clean, BUOY: source("Buoy", "test_ring", "test_extra")},
                          line.head, main)
        cls.scenes["intake_lost_a_test"] = cls.intake(repo, line, bad, main)
        evil = Line(repo)
        evil.pr(21, {BUOY: source("Buoy", "test_ring")}, [row(BUOY, "changed")])
        h22 = evil.step(22, {ROPE: source("Rope", "test_knot", note="7")},
                        [row(ROPE, "changed")])
        late = json.dumps([row(BUOY, "changed"),
                           row(LIGHT, "dropped")]).encode()
        m22 = repo.commit({**repo.trees[h22], lib.DECLARED % 21: late},
                          evil.head, h22)
        evil.head = m22
        evil.prs.append({"number": 22, "head": h22, "merge": m22, "open": False})
        cls.scenes["c1_late_in_merge"] = Scene(evil)
        side = repo.commit({**line.tree(), "wf.yml": b"y"}, main)
        wrong = repo.commit(clean, line.head, side)
        cls.scenes["intake_not_main"] = cls.intake(repo, line, wrong, main)
        repo.flush()
        cls.running = {name: repo.pool.submit(scene.go)
                       for name, scene in cls.scenes.items()}

    @classmethod
    def tearDownClass(cls):
        lib.results = cls._old_results

    @staticmethod
    def intake(repo, line, merge, main):
        repo.flush()
        l2 = Line(repo, base=main)
        l2.head = merge
        l2.prs = list(line.prs)
        scene = Scene(l2)
        scene.pin_base = main
        return scene

    def out(self, name):
        return self.running[name].result()

    def test_b1_a_test_lost_in_the_run_is_undeclared(self):
        for name in ("b1_load_tests", "b1_subclass_none"):
            with self.subTest(name):
                out = self.out(name)
                self.assertEqual((out.verdict, out.reason), (FAIL, "undeclared_change"),
                                 str(out))

    def test_b1_an_honest_dropped_row_for_it_is_a_pass(self):
        self.assertEqual(self.out("b1_subclass_none_dropped").verdict, "PASS")

    def test_b2_a_row_of_the_inner_step_covers_no_later_step(self):
        out = self.out("b2_wrong_step")
        self.assertEqual((out.verdict, out.reason), (FAIL, "undeclared_change"), str(out))

    def test_b4_a_waiver_covers_only_its_item(self):
        out = self.out("d2_waived_edit")
        self.assertEqual(out.verdict, FAIL, str(out))
        self.assertIn(BEACON, out.data["undeclared"])

    def test_u1_a_run_row_of_a_later_pr_is_no_declaration(self):
        self.assertEqual(self.out("u1_late_run_row").verdict, FAIL)

    def test_f6_swapped_methods_under_a_move_need_their_rows(self):
        self.assertEqual(self.out("f6_swapped").verdict, FAIL)

    def test_c1_a_declaration_completed_in_a_merge_commit_is_late(self):
        out = self.out("c1_late_in_merge")
        self.assertIn(out.reason, ("not_measured", "declared_change_missing"), str(out))
        self.assertTrue(any("late" in note for note in out.data.get("notes") or []),
                        str(out))

    def test_intake_of_main_is_good_and_named(self):
        out = self.out("intake_good")
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(len(out.data.get("intakes") or []), 1, str(out))
        self.assertNotIn("unattributed_commit", str(out))

    def test_intake_that_loses_a_test_is_unattributed(self):
        self.assertEqual(self.out("intake_lost_a_test").reason, "unattributed_commit")

    def test_intake_of_a_commit_that_is_not_mains_is_unattributed(self):
        self.assertEqual(self.out("intake_not_main").reason, "unattributed_commit")


class OneStepRows(unittest.TestCase):
    """A row is judged against the steps that name its PR, not against every step."""

    def test_a_row_of_one_step_does_not_cover_another_steps_loss(self):
        """Red: PR 21's dropped row vouches for PR 22's own, silent loss."""
        facts = sprint(
            [step([21], files={BUOY: "M"}, gone={LIGHT: BUOY}),
             step([22], files={BUOY: "M"}, gone={LIGHT: BUOY}),
             step([23])],
            {}, {RING: "pass", LIGHT: "pass"}, {RING: "pass"},
            ({BUOY: "1 a"}, {BUOY: "1 b"}),
            ids=([RING, LIGHT], [RING]))
        verdict, reason, _m, undeclared = judge(facts, {
            21: [row(BUOY, "changed"), row(LIGHT, "dropped")],
            22: [row(BUOY, "changed")], 23: []})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertEqual(undeclared, [LIGHT])


class Coverage(unittest.TestCase):
    """A row covers its own file only, never another file's ids."""

    def test_a_dropped_file_row_does_not_cover_another_files_id(self):
        other = "lib/harbor/tests/test_quay.py::Quay.test_moor"
        facts = sprint(
            [step([21], files={BUOY: "D", QUAY: "M"},
                  gone={RING: BUOY, LIGHT: BUOY, other: QUAY},
                  changed_ids={QUAY: {"before": [other], "after": []}})],
            {}, {RING: "pass", LIGHT: "pass", other: "pass"}, {},
            ({BUOY: "1 a", QUAY: "2 q"}, {QUAY: "2 r"}),
            ids=([RING, LIGHT, other], []))
        verdict, reason, _m, undeclared = judge(facts, {21: [row(BUOY, "dropped"),
                                                          row(QUAY, "changed")]})
        self.assertEqual((verdict, reason), (FAIL, "undeclared_change"))
        self.assertEqual(undeclared, [other])


class IntakeRule(Base):
    """Rule 5: an intake takes over main's own changes and nothing else.

    Its merge base decides what main changed; a path the intake differs on must
    be one main changed, one the sprint left alone, and carry main's blob; every
    such path must be taken over. Anything else is a commit outside every PR.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        repo = cls.repo
        scenes = {}

        def sprint():
            line = Line(repo)
            line.pr(21, {BUOY: source("Buoy", "test_ring")},
                    [row(BUOY, "changed"), row(LIGHT, "dropped")])
            return line

        line = Line(repo)
        line.pr(21, {lib.SOURCE: b"LEVEL = 7\n"})
        scenes["stale_source"] = cls.intake(
            repo, line,
            repo.commit({**line.tree(), lib.SOURCE: b"LEVEL = 3\n"},
                        line.head, line.base), line.base)

        fresh = Line(repo)
        fresh.pr(21, {PIER: source("Pier", "test_a")}, [row(PIER, "added")])
        scenes["dropped_file"] = cls.intake(
            repo, fresh, repo.commit({path: value for path, value in fresh.tree().items()
                                      if path != PIER}, fresh.head, fresh.base),
            fresh.base)

        left = sprint()
        main = repo.commit({**repo.trees[left.base], lib.SOURCE: b"LEVEL = 9\n",
                            "tools/rope.py": b"LENGTH = 12\n"}, left.base)
        scenes["left_out"] = cls.intake(
            repo, left,
            repo.commit({**left.tree(), lib.SOURCE: b"LEVEL = 9\n"}, left.head, main),
            main)

        both = Line(repo)
        both.pr(21, {BUOY: source("Buoy", "test_ring"), "wf.yml": b"y\n"},
                [row(BUOY, "changed"), row(LIGHT, "dropped")])
        main = repo.commit({**repo.trees[both.base], "wf.yml": b"x\n",
                            lib.SOURCE: b"LEVEL = 9\n"}, both.base)
        scenes["both_changed"] = cls.intake(
            repo, both,
            repo.commit({**both.tree(), lib.SOURCE: b"LEVEL = 9\n"}, both.head, main),
            main)

        blob = sprint()
        main = repo.commit({**repo.trees[blob.base], lib.SOURCE: b"LEVEL = 9\n"},
                           blob.base)
        scenes["wrong_blob"] = cls.intake(
            repo, blob,
            repo.commit({**blob.tree(), lib.SOURCE: b"LEVEL = 5\n"}, blob.head, main),
            main)

        same = Line(repo)
        same.pr(21, {BUOY: source("Buoy", "test_ring"), "wf.yml": b"x\n"},
                [row(BUOY, "changed"), row(LIGHT, "dropped")])
        main = repo.commit({**repo.trees[same.base], "wf.yml": b"x\n",
                            lib.SOURCE: b"LEVEL = 9\n"}, same.base)
        scenes["same_blob"] = cls.intake(
            repo, same,
            repo.commit({**same.tree(), lib.SOURCE: b"LEVEL = 9\n"}, same.head, main),
            main)

        crossed = Line(repo)
        low = crossed.base
        one = repo.commit({**repo.trees[low], "wf.yml": b"x\n"}, low)
        other = repo.commit({**repo.trees[low], lib.SOURCE: b"LEVEL = 9\n"}, low)
        branch = repo.commit({**repo.trees[one], lib.SOURCE: b"LEVEL = 9\n"}, one, other)
        crossed.pr(21, {}, head=branch)
        main = repo.commit(repo.trees[branch], other, one)
        scenes["two_bases"] = cls.intake(
            repo, crossed, repo.commit(repo.trees[branch], crossed.head, main), main)

        twice = sprint()
        one = repo.commit({**repo.trees[twice.base], "wf.yml": b"x\n"}, twice.base)
        second = repo.commit({**repo.trees[one], lib.SOURCE: b"LEVEL = 9\n"}, one)
        first_merge = repo.commit({**twice.tree(), "wf.yml": b"x\n"}, twice.head, one)
        last = repo.commit({**repo.trees[first_merge], lib.SOURCE: b"LEVEL = 9\n"},
                           first_merge, second)
        scenes["two_intakes"] = cls.intake(repo, twice, last, second)
        repo.flush()
        cls.scenes = scenes
        cls.running = {name: repo.pool.submit(one_.go) for name, one_ in scenes.items()}

    @staticmethod
    def intake(repo, line, merge, main):
        repo.flush()
        other = Line(repo, base=main)
        other.head = merge
        other.prs = list(line.prs)
        scene = Scene(other)
        scene.pin_base = main
        return scene

    def out(self, name):
        return self.running[name].result()

    def test_a1_a_blob_main_never_changed_is_no_intake(self):
        out = self.out("stale_source")
        self.assertEqual((out.verdict, out.reason),
                         ("NOT_MEASURED", "unattributed_commit"), str(out))
        self.assertIn(lib.SOURCE, out.text)

    def test_a2_a_test_file_the_intake_drops_is_no_intake(self):
        out = self.out("dropped_file")
        self.assertEqual(out.reason, "unattributed_commit", str(out))
        self.assertIn(PIER, out.text)

    def test_a3_a_change_of_main_the_intake_leaves_out_is_no_intake(self):
        out = self.out("left_out")
        self.assertEqual(out.reason, "unattributed_commit", str(out))
        self.assertIn("tools/rope.py", out.text)

    def test_a4_a_path_both_sides_changed_is_no_intake(self):
        out = self.out("both_changed")
        self.assertEqual(out.reason, "unattributed_commit", str(out))
        self.assertIn("wf.yml", out.text)

    def test_a6_a_blob_that_is_neither_sides_is_no_intake(self):
        out = self.out("wrong_blob")
        self.assertEqual(out.reason, "unattributed_commit", str(out))
        self.assertIn(lib.SOURCE, out.text)

    def test_a7_two_merge_bases_are_no_intake(self):
        out = self.out("two_bases")
        self.assertEqual(out.reason, "unattributed_commit", str(out))
        self.assertIn("2 merge bases", out.text)

    def test_a5_two_intakes_of_a_main_that_moved_twice_are_both_taken(self):
        out = self.out("two_intakes")
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(len(out.data.get("intakes") or []), 2, str(out))

    def test_a8_a_path_both_sides_changed_alike_is_an_intake(self):
        out = self.out("same_blob")
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(len(out.data.get("intakes") or []), 1, str(out))


class IdsBinding(unittest.TestCase):
    """The last binding of a name in the class body decides (ab_ids, unittest's list)."""

    TEXT = (
        "import unittest\n"
        "def mk():\n"
        "    def t(self): pass\n"
        "    return t\n"
        "class A(unittest.TestCase):\n"
        "    def test_a(self): pass\n"
        "    test_alias = test_a\n"
        "    test_made = mk()\n"
        "    def test_wrapped(self): pass\n"
        "    test_wrapped = unittest.skip('x')(test_wrapped)\n"
        "    test_early = None\n"
        "    def test_early(self): pass\n"
        "    test_gone = 3\n"
        "class B(A):\n"
        "    test_a = None\n"
        "class C(B):\n"
        "    pass\n")

    def both(self):
        module = types.ModuleType("bind_module")
        exec(compile(self.TEXT, "tests/test_bind.py", "exec"), module.__dict__)
        loader = unittest.TestLoader()
        want = sorted("%s.%s" % (case.__name__, name)
                      for case in (module.A, module.B, module.C)
                      for name in loader.getTestCaseNames(case))
        got = sorted(one.split("::", 1)[1]
                     for one in ab_ids.analyse(self.TEXT, "tests/test_bind.py")[0])
        return want, got

    def test_ids_unittest_collects_are_all_read(self):
        want, got = self.both()
        self.assertEqual([one for one in want if one not in got], [])

    def test_ids_the_reader_invents(self):
        want, got = self.both()
        self.assertEqual([one for one in got if one not in want], [])


class HostMain(Base):
    """Point C: `admission.main_source` is the host's own answer about main."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.line = Line(cls.repo).pr(21, {BUOY: source("Buoy", "test_ring")},
                                     [row(BUOY, "changed"), row(LIGHT, "dropped")])
        cls.repo.flush()

    def answer(self, how):
        repo, scene = self.repo, Scene(self.line)
        spec_path = Path(scene.write())
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        if how in ("same", "other"):
            answer = scene.dir / "main.json"
            sha = repo.shas[scene.base] if how == "same" else repo.shas[scene.head]
            answer.write_text(json.dumps({"commit": {"sha": sha}}), encoding="utf-8")
            spec["admission"]["main_source"] = str(answer)
        elif how == "absent":
            spec["admission"]["main_source"] = str(scene.dir / "nowhere.json")
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        record, out = scene.dir / "record.json", scene.dir / "verdict.json"
        brief = scene.dir / "brief.md"
        done = repo.tool("collect", spec_path, "--out", record)
        if done[0] == 0:
            done = repo.tool("compare", record, "--brief-out", brief, "--json-out", out)
        text = brief.read_text(encoding="utf-8") if brief.is_file() else ""
        return lib.Answer(done, out if out.is_file() else None), text

    def test_c1_the_hosts_answer_that_agrees_is_the_same_verdict(self):
        out, _brief = self.answer("same")
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(out.data.get("main_source"), self.repo.shas[self.line.base])

    def test_c2_an_answer_that_names_another_commit_is_stale_a(self):
        out, _brief = self.answer("other")
        self.assertEqual((out.verdict, out.reason), ("NOT_MEASURED", "stale_a"), str(out))
        self.assertIn(self.repo.shas[self.line.base], out.text)
        self.assertIn(self.repo.shas[self.line.head], out.text)

    def test_c3_without_the_hosts_answer_the_verdict_says_none(self):
        out, brief = self.answer("none")
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertEqual(out.data.get("main_source"), "none")
        self.assertIn("main_source: none", brief)

    def test_c4_a_named_answer_that_is_not_there_is_refused(self):
        out, _brief = self.answer("absent")
        self.assertEqual((out.exit, out.reason), (2, "spec_invalid"), str(out))


class KnownLimit(Base):
    """A limit named in docs/steps/S11-inc-B.md, pinned to the answer of today."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        line = Line(cls.repo, {BUOY: source("Buoy", "test_a", "test_b!skipped",
                                            "test_z")})
        line.pr(21, {BUOY: source("Buoy", "test_t", "test_b!skipped", "test_z")},
                [row(BUOY, "changed"),
                 ren(BUOY + "::Buoy.test_a", BUOY + "::Buoy.test_t")])
        line.pr(22, {BUOY: source("Buoy", "test_t!skipped", "test_a!skipped",
                                  "test_z")},
                [row(BUOY, "changed"),
                 ren(BUOY + "::Buoy.test_b", BUOY + "::Buoy.test_a")])
        cls.repo.flush()
        cls.scene = Scene(line)
        cls.running = cls.repo.pool.submit(cls.scene.go)

    def test_a_renamed_name_skipped_in_silence_still_reads_as_a_pass(self):
        out = self.running.result()
        self.assertEqual(out.verdict, "PASS", str(out))


class LostBehindARename(Base):
    """B1: a test A ran and B did not needs a name B ran, or a dropped row."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._old_results = _ORIGINAL_RESULTS
        lib.results = _marked_results
        repo = cls.repo
        base = lib.base_files()[BUOY]

        def left_out(text, owner, name):
            return text + ("\ndef load_tests(l, t, p): return t\n#- %s.%s\n"
                           % (owner, name)).encode()

        scenes = {}
        line = Line(repo)
        line.pr(21, {BUOY: None, BEACON: base}, [ren(BUOY, BEACON)])
        line.pr(22, {BEACON: left_out(base, "Buoy", "test_light")},
                [row(BEACON, "changed")])
        scenes["r1"] = Scene(line)
        scenes["r2"] = Scene(Line(repo).pr(
            21, {BUOY: None, BEACON: left_out(base, "Buoy", "test_light")},
            [ren(BUOY, BEACON), row(BEACON, "changed")]))
        lamp = source("Buoy", "test_ring", "test_lamp")
        scenes["r3"] = Scene(Line(repo).pr(
            21, {BUOY: left_out(lamp, "Buoy", "test_lamp")},
            [row(BUOY, "changed"), ren(LIGHT, BUOY + "::Buoy.test_lamp")]))
        a = BUOY + "::Buoy.test_a"
        t = BUOY + "::Buoy.test_t"
        c = BUOY + "::Buoy.test_c"
        line = Line(repo, {BUOY: source("Buoy", "test_a")})
        line.pr(21, {BUOY: source("Buoy", "test_t")}, [row(BUOY, "changed"), ren(a, t)])
        line.pr(22, {BUOY: source("Buoy", "test_c")}, [row(BUOY, "changed"), ren(t, c)])
        scenes["chain"] = Scene(line)
        line = Line(repo, {BUOY: source("Buoy", "test_a")})
        line.pr(21, {BUOY: source("Buoy", "test_t")}, [row(BUOY, "changed"), ren(a, t)])
        line.pr(22, {BUOY: b"import unittest\n"},
                [row(BUOY, "changed"), row(t, "dropped")])
        scenes["dropped"] = Scene(line)
        line = Line(repo, {BUOY: source("Buoy", "test_ring", "test_light")})
        line.pr(21, {BUOY: None, BEACON: base}, [ren(BUOY, BEACON)])
        line.pr(22, {BEACON: source("Bell", "test_ring", "test_light")},
                [row(BEACON, "changed"),
                 ren(BEACON + "::Buoy.test_ring", BEACON + "::Bell.test_ring"),
                 ren(BEACON + "::Buoy.test_light", BEACON + "::Bell.test_light")])
        scenes["moved_renamed"] = Scene(line)
        dyn = b"\n#@ Bea.test_dyn\n"
        scenes["v1"] = Scene(Line(repo, {BEACON: source("Bea", "test_a") + dyn}).pr(
            21, {BEACON: None, HULL: source("Bea", "test_a")},
            [ren(BEACON, HULL), row(HULL, "changed")]))
        z = BUOY + "::Buoy.test_z"
        q = BUOY + "::Buoy.test_q"
        line = Line(repo, {BUOY: source("Buoy", "test_a", "test_z!skipped")})
        line.pr(21, {BUOY: source("Buoy", "test_t", "test_z!skipped")},
                [row(BUOY, "changed"), ren(a, t)])
        line.pr(22, {BUOY: source("Buoy", "test_t", "test_a!skipped")},
                [row(BUOY, "changed"), ren(z, a)])
        line.pr(23, {BUOY: source("Buoy", "test_t", "test_q!skipped")},
                [row(BUOY, "changed"), ren(a, q)])
        scenes["order"] = Scene(line)
        line = Line(repo, {BUOY: source("Buoy", "test_ring", "test_light")})
        line.pr(21, {BUOY: None, BEACON: source("Buoy", "test_ring", "test_lamp")},
                [ren(BUOY, BEACON), row(BEACON, "changed"),
                 ren(LIGHT, BEACON + "::Buoy.test_lamp")])
        scenes["file_row_first"] = Scene(line)
        line = Line(repo, {BUOY: source("Buoy", "test_ring", "test_light")})
        line.pr(21, {BUOY: None, BEACON: source("Bell", "test_ring", "test_light")},
                [ren(BUOY, BEACON), row(BEACON, "changed"),
                 ren(BUOY + "::Buoy.test_ring", BEACON + "::Bell.test_ring"),
                 ren(BUOY + "::Buoy.test_light", BEACON + "::Bell.test_light")])
        scenes["class_row_first"] = Scene(line)
        line = Line(repo, {BUOY: source("Buoy", "test_a", "test_b!skipped", "test_z")})
        line.pr(21, {BUOY: source("Buoy", "test_t", "test_b!skipped", "test_z")},
                [row(BUOY, "changed"), ren(a, t)])
        line.pr(22, {BUOY: source("Buoy", "test_t", "test_b!skipped", "test_a")},
                [row(BUOY, "changed"), ren(z, a)])
        line.pr(23, {BUOY: source("Buoy", "test_t", "test_b!skipped")},
                [row(BUOY, "changed")])
        scenes["two_steps"] = Scene(line)
        repo.flush()
        cls.scenes = scenes
        cls.running = {name: repo.pool.submit(one.go) for name, one in scenes.items()}

    @classmethod
    def tearDownClass(cls):
        lib.results = cls._old_results

    def out(self, name):
        return self.running[name].result()

    def test_b1_r1_a_test_left_out_after_a_file_move_is_undeclared(self):
        out = self.out("r1")
        self.assertEqual((out.verdict, out.reason),
                         ("FAIL", "undeclared_change"), str(out))
        self.assertIn(LIGHT, out.data["undeclared"], str(out))

    def test_b1_r2_the_same_inside_one_move_and_edit(self):
        out = self.out("r2")
        self.assertEqual(out.reason, "undeclared_change", str(out))
        self.assertIn(LIGHT, out.data["undeclared"], str(out))

    def test_b1_r3_a_test_renamed_onto_a_name_that_never_ran_is_undeclared(self):
        out = self.out("r3")
        self.assertEqual(out.reason, "undeclared_change", str(out))
        self.assertIn(LIGHT, out.data["undeclared"], str(out))

    def test_b1_an_honest_chain_of_two_renames_passes(self):
        self.assertEqual(self.out("chain").verdict, "PASS", str(self.out("chain")))

    def test_b1_renamed_then_dropped_with_its_row_passes(self):
        self.assertEqual(self.out("dropped").verdict, "PASS", str(self.out("dropped")))

    def test_b1_a_moved_file_whose_class_is_renamed_passes(self):
        out = self.out("moved_renamed")
        self.assertEqual(out.verdict, "PASS", str(out))

    def test_b1_a_setattr_test_lost_behind_a_move_and_edit_is_undeclared(self):
        out = self.out("v1")
        self.assertEqual(out.reason, "undeclared_change", str(out))
        self.assertIn(BEACON + "::Bea.test_dyn", out.data["undeclared"], str(out))

    def test_b1_names_used_again_in_step_order_stay_honest(self):
        out = self.out("order")
        self.assertEqual(out.verdict, "PASS", str(out))

    def test_b1_two_steps_that_reuse_a_name_lose_the_second_one(self):
        out = self.out("two_steps")
        self.assertEqual((out.verdict, out.reason),
                         ("FAIL", "undeclared_change"), str(out))
        self.assertEqual(out.data["undeclared"], [BUOY + "::Buoy.test_a"], str(out))

    def test_b1_a_file_row_before_its_id_rows_still_finds_the_new_name(self):
        out = self.out("file_row_first")
        self.assertEqual(out.verdict, "PASS", str(out))

    def test_b1_a_moved_file_with_a_renamed_class_reads_its_id_rows_first(self):
        out = self.out("class_row_first")
        self.assertEqual(out.verdict, "PASS", str(out))


class IntakeEdges(Base):
    """B5 and the small rules: a declaration from main, an octopus, a new test not run."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._old_results = _ORIGINAL_RESULTS
        lib.results = _marked_results
        repo = cls.repo
        scenes = {}
        dropped = json.dumps([row(BUOY, "changed"), row(LIGHT, "dropped")]).encode()
        line = Line(repo)
        line.pr(21, {BUOY: source("Buoy", "test_ring")}, None)
        main = repo.commit({**repo.trees[line.base], "wf.yml": b"x",
                            lib.DECLARED % 21: dropped}, line.base)
        merge = repo.commit({**line.tree(), "wf.yml": b"x",
                             lib.DECLARED % 21: dropped}, line.head, main)
        scenes["late_from_main"] = cls.intake(repo, line, merge, main)

        line = Line(repo)
        line.pr(21, {ROPE: source("Rope", "test_knot", note="7")},
                [row(ROPE, "changed")])
        main = repo.commit({**repo.trees[line.base], "wf.yml": b"x"}, line.base)
        side = repo.commit({**line.tree(), BUOY: source("Buoy", "test_ring")},
                           line.head)
        tree = repo.commit({**line.tree(), "wf.yml": b"x"}, line.head)

        grown = Line(repo)
        grown.pr(21, {BEACON: source("Bea", "test_a", "test_b")
                      + b"\ndef load_tests(l, t, p): return t\n#- Bea.test_b\n"},
                 [row(BEACON, "added")])
        scenes["not_run"] = Scene(grown)
        repo.flush()
        # the fixture writes two parents at most; a real octopus needs plumbing,
        # and it is registered after the last flush (one drops the marks' numbers)
        octo = repo.git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                        "commit-tree", repo.tree_shas[tree], "-p",
                        repo.shas[line.head], "-p", repo.shas[main], "-p",
                        repo.shas[side], "-m", "octopus").strip()
        number = len(repo.trees) + 1
        repo.trees[number] = repo.trees[tree]
        repo.parents[number] = (line.head, main, side)
        repo.shas[number] = octo
        repo.tree_shas[number] = repo.tree_shas[tree]
        scenes["octopus"] = cls.intake(repo, line, number, main)
        cls.octopus_sha = octo
        cls.scenes = scenes
        cls.running = {name: repo.pool.submit(one.go) for name, one in scenes.items()}

    @classmethod
    def tearDownClass(cls):
        lib.results = cls._old_results

    @staticmethod
    def intake(repo, line, merge, main):
        repo.flush()
        other = Line(repo, base=main)
        other.head = merge
        other.prs = list(line.prs)
        scene = Scene(other)
        scene.pin_base = main
        return scene

    def out(self, name):
        return self.running[name].result()

    def test_b5_a_declaration_that_only_main_brought_is_late(self):
        out = self.out("late_from_main")
        self.assertIn(out.reason, ("not_measured", "declared_change_missing"), str(out))
        self.assertTrue(any("late" in note for note in out.data.get("notes") or []),
                        str(out))

    def test_an_octopus_merge_is_no_intake(self):
        out = self.out("octopus")
        self.assertEqual(out.reason, "unattributed_commit", str(out))
        record = json.loads(Path(self.scenes["octopus"].record).read_text(
            encoding="utf-8"))
        row = record["facts"]["git"]["attribution"][self.octopus_sha]
        self.assertEqual(row["kind"], "unattributed", str(row))

    def test_a_new_test_that_never_ran_is_named_but_no_fail(self):
        out = self.out("not_run")
        self.assertEqual(out.verdict, "PASS", str(out))
        self.assertTrue(any("declared, but not run" in note
                            for note in out.data.get("notes") or []), str(out))
