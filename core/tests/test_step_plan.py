#!/usr/bin/env python3
"""The S2 step plan: every acceptance item owned once, no file in two packages.

The brief for this lane says the step plan must settle the seven 4.3a defaults,
split wave 2 into twelve packages with disjoint files and tables, give each
package the acceptance and carried items it owns with the test that proves each,
and leave no acceptance item of the S2 row, the S2 scope or the 5/5.1 rows
naming S2 without exactly one owner.

A document cannot be trusted to say that about itself, so this suite reads
`docs/steps/S2-plan.json` (the machine-readable copy), checks the invariants, and
checks that `docs/steps/S2.md` renders the same ownership. The `REQUIRED` map
below is a **floor**: every item it names must be owned, and a package that
lands may add items to the plan without editing this test (F1). Dropping an item
still fails.

Run: python -m unittest discover -s core/tests -v
"""
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / "docs" / "steps" / "S2-plan.json"
DOC = ROOT / "docs" / "steps" / "S2.md"
sys.path.insert(0, str(ROOT / "core"))

import interfaces  # noqa: E402

REQUIRED = {'ab-1-verdict-and-waiver-record': '4.3 S2 R24 (for S6)', 'aut-1-expired-grant-refused': '5 #1 (missing/expired grant refused)', 'aut-1-free-expression-refused': '4.3 S2 (AUT-1 R9)', 'aut-1-grant-passes-exactly-one-merge': '5 #1 (AUT-1, S2 leg)', 'aut-1-hold-releases-in-one-tick': '4.3 S2; 5 OM1-05/12', 'aut-1-hold-without-predicate-refused': '4.3 S2; 5 OM1-05/12', 'aut-1-non-gated-work-during-hold': '5 OM1-05/12 (AUT-1, S2/S7a)', 'aut-1-wrongly-marked-yours-released-with-reason': '5.1 AUT-1/AUT-7 row (AUT-1 R24)', 'aut-2-non-owner-ruling-rejected': '5 #18 (AUT-2: a non-owner ruling is rejected)', 'aut-2-rulings-imported-from-manifest': '4.3 S2 (the 7.1 rulings and the 12 scopes from one blob)', 'aut-2-scope-and-hash-changed-not-approved': "4.3 S2 AUT-2 R21 ('a later commit that changes a scope together with its hash is not that blob')", 'aut-2-scope-edited-after-g0-not-approved': '4.3 S2; 5 #18', 'aut-2-scopes-imported-from-manifest': '4.3 S2; AUT-2 R20/R21', 'aut-2-ticket-text-never-a-directive': '5 R070 (AUT-2)', 'aut-2-transcript-creates-no-approval': '5 #18 (AUT-2)', 'aut-2-two-relays-same-name': '5.1 RUN-2/LED-3/AUT-2 row (relays)', 'aut-7-agent-supplied-measurement-refused': '4.3 S2; 5 OM1-15/16', 'aut-7-candidate-name-measurement-refused': "5.1 R24 (AUT-7: 'a measurement that answers by the candidate's name is refused')", 'aut-7-conditional-stays-open': '4.3 S2; 5 OM1-15/16', 'aut-7-one-result-for-every-candidate-refused': '4.3 S2; 5 OM1-15/16', 'aut-7-verbatim-rule-kept': "AUT-7 (the owner's rule is the acceptance text); 5 OM1-15/16", 'gov-5-missing-usage-is-unknown': '5.1 R076/I11 (GOV-5)', 'gov-6-cap-follows-readings': '4.3 S2; 5 #50 (GOV-6, S2 leg); 5.1 SoT D33', 'gov-6-corrupt-slot-row-held': '4.3 S2 (GOV-6: unreadable = held)', 'gov-6-killed-tree-frees-slot': '5.1 SoT D33 (GOV-6)', 'gov-6-over-cap-dispatch-refused': "5 #50 (GOV-6, S7a leg): the plan's S7a row says 'dispatch above the computed cap refused'; the S2 leg is `gov-6-slot-request-over-cap-refused`", 'gov-6-slot-request-over-cap-refused': "S2 scope ('GOV-6 (row 50; 5.1): over-cap dispatch is refused'): the meter refuses a slot request above the cap it computed", 'if-ab-record-shape': '4.3 S2 R24 (the A/B verdict and waiver record for S6); AB-1', 'if-cfg1-data-policy-field': '4.3 S2 R9; CFG-1; 5.1 SoT I14/Q3', 'if-freeze-hash': '4.3 S2 R24; 4.9', 'if-interfaces-and-signatures-frozen': '4.3 S2 R7/R9; 4.3a', 'if-state-vocabulary-closed': '4.3 S2 (R7 interface-first); LED-1 R6', 'led-1-agent-state-service-write-denied': '4.3 S2', 'led-1-anchor-prefix-rewrite-caught': '4.3 S2 R22; LED-1 R22', 'led-1-board-shows-ledger-after-restart': '5 #62 (LED-1, S2/S9)', 'led-1-failed-schema-change-old-release': '5.1 Neon R24 (LED-1 R24)', 'led-1-loop-state-moved-to-control': '4.3 S2; S2 scope files; LED-1', 'led-1-restore-drill': '4.3 S2; 3.4', 'led-1-restore-older-than-remote-write': '4.3 S2 R11 (the later-used grant is held as OUTCOME_UNKNOWN)', 'led-1-schema-version-refused': 'LED-1 R11', 'led-1-stale-revision-and-duplicate-event-refused': '4.3 S2; 5 #62; 5.1 R059/I2', 'led-2-24h-grant-from-fixture': '4.3 S2; 5 #60', 'led-2-change-on-ticket-a-leaves-b-valid': '5.1 Neon R24 (LED-1/LED-2 row)', 'led-2-cold-start-within-ten-minutes': '4.3 S2 (cold start <= 10 min)', 'led-2-stale-register-refused': '4.3 S2; 5 R9 (LED-2)', 'led-3-17-ticket-receipt-refused': '5 #23 (LED-3)', 'led-3-crlf-lf-one-hash': '5.1 RUN-2/LED-3 row (CRLF and LF give one hash)', 'led-3-differing-tree-receipt': '5 #16 (LED-3)', 'led-3-one-changed-byte-found': '5.1 RUN-2/LED-3 row (one changed byte)', 'led-3-spool-supplied-result-and-missing-field-refused': "4.3 S2 R11; 5 #23 ('agent cannot write receipts': the store is the governor's, and the OS half is S1a's probe); 5.1 R087 (LED-3)", 'led-4-killed-after-write-one-row': '4.3 S2; 5.1 Neon R24 (LED-4)', 'led-4-m07-stub-and-raw-tool-drift': '5 #11 (LED-4)', 'led-6-copied-prompt-id-unattributed': '5.1 Neon R24 (LED-6)', 'led-6-governor-prompt-id-attribution': '4.3 S2 R20 (LED-6)', 'led-6-midturn-captured-count': '4.3 S2; 5 OM1-01', 'led-6-om1-pass-incomplete-reported': '5 OM1-01 (OM1 replay: the pass is reported incomplete with the 44 uncovered messages and the undumped window); S11-inc renders it', 'mrg-3-base-ref-test-in-b-run': '5.1 MRG-3/MRG-2 row R24', 'mrg-3-derived-file': '4.3 S2; 5 #45', 'mrg-3-eject-and-recompose': '4.3 S2; 5 #45', 'mrg-3-hand-resolved-conflict-named': 'S2 scope (added); 5.1 MRG-3/MRG-2', 'mrg-3-integration-run': '4.3 S2 R9 (integration CI run on the composed tree)', 'mrg-3-stale-head': '4.3 S2; 5 #45; 5.1 MRG-3', 'mrg-3-treadmill-replay': '4.3 S2 R15; 5 #45', 'mrg-3-union-without-run': '4.3 S2; 5 #45', 'run2-brief-arrives-whole': "S10 (the S2 scope's added list names RUN-2 with S10: 'a brief of many lines arrives whole (digest read back) with its output file and limits'; the launcher that writes a brief is S10's)", 'run4-verifier-home-pins': "CARRY.md (S1b): `create_isolated_home` defaults role='worker'; RUN-4's S7a leg creates the child home", 'sessions-imported-from-bootstrap': '4.3 S2 R21; 4.5', 'sto-2-expired-lease-living-child-held': '5.1 STO-2 row', 'sto-2-lease-past-end-pages': '5.1 STO-2 row R24; STO-2', 'sto-2-leftover-worktree-fails-close': '5 #55 (STO-2)', 'sto-2-reused-pid-not-alive': '5.1 STO-2 row R24', 'sto-2-second-remote-write-lease-refused': '4.3 S2; 5 #61; 5.1 SoT I4', 'sto-2-two-runs-one-lease': '5.1 STO-2 row (S2 leg)', 'sto-4-missing-store-not-no-incidents': 'S2 scope; S1b carry (STO-4)', 'sto-4-seeded-key-blocks-one-lane': '5.1 Neon R24 (AUT-1/AUT-7/STO-4 row): a seeded key blocks its lane and no other', 'sto-6-outbound-write-policy-pair': 'scope; 5.1 SoT I14/Q3 (S2 at GA)', 'sto1-seat-override-and-pilot-roots': "CARRY.md (S1a): `seat_override.py` and `pilot.py` hard-coded roots have no owner; STO-1's S7a leg is where the worker paths are created"}

WAVE_1 = ("S2-IF", "S2-MT")
PACKAGES = tuple("P%02d" % n for n in range(1, 13))
LATER_STEPS = ("S7a", "S10")
SCOPE_FILES = ("harnesses/kimi-code/loop/loopctl.py",
               "harnesses/kimi-code/hooks/proctor_advancement_gate.ps1",
               "harnesses/kimi-code/runner/runner.py")


def load():
    return json.loads(PLAN.read_text(encoding="utf-8"))


def all_units(plan):
    return list(plan["wave_1"]) + list(plan["packages"])


class PlanShapeTest(unittest.TestCase):
    def setUp(self):
        self.plan = load()

    def test_twelve_wave_2_packages_and_two_wave_1_lanes(self):
        self.assertEqual([p["id"] for p in self.plan["packages"]], list(PACKAGES))
        self.assertEqual([lane["id"] for lane in self.plan["wave_1"]], list(WAVE_1))

    def test_every_package_names_files_a_table_claim_an_interface_and_tests(self):
        for pkg in self.plan["packages"]:
            with self.subTest(package=pkg["id"]):
                self.assertTrue(pkg["files"], "no new file")
                self.assertTrue(pkg["interface"], "no interface")
                for item in pkg["acceptance"]:
                    self.assertIn(item, pkg.get("tests", {}),
                                  f"{pkg['id']} owns {item} with no test")
                for path in pkg["files"]:
                    self.assertNotIn("\\", path)
                    self.assertTrue(
                        path.startswith(("core/", "harnesses/", "scripts/",
                                         "packages/")), path)

    def test_a_package_may_add_a_file_and_an_item_without_editing_this_test(self):
        """F1: landing a package is a plan edit by that package, not a test edit.

        The same invariants are re-run on a plan with one more file and one more
        acceptance item; nothing here reads the disk, so a landed file cannot
        make the shared test fail.
        """
        plan = load()
        grown = json.loads(json.dumps(plan))
        pkg = next(entry for entry in grown["packages"] if entry["id"] == "P02")
        pkg["files"].append("core/ledger_extra.py")
        pkg["acceptance"].append("ledger-extra-item")
        pkg["tests"]["ledger-extra-item"] = "core/tests/test_ledger.py::Extra.test_it"
        grown["sources"]["ledger-extra-item"] = "a package's own addition"

        seen = {}
        for unit in all_units(grown):
            for path in unit["files"]:
                self.assertNotIn(path, seen)
                seen[path] = unit["id"]
        owners = {}
        for unit in all_units(grown):
            for item in unit["acceptance"]:
                self.assertNotIn(item, owners)
                owners[item] = unit["id"]
        for item, step in grown["later"].items():
            owners[item] = step
        self.assertIn("ledger-extra-item", owners)
        self.assertTrue(set(REQUIRED) <= set(owners))

    def test_no_package_is_held_and_a_held_one_would_say_why(self):
        """F5, as ruled: AUT-4 was ruled on 2026-12-24 and `S2-P11-B` routed
        `core/incidents.py`'s call sites, so **no** package is held now.

        The rule the check keeps: a package that is held carries the reason in
        its own words, so a later hold cannot arrive without one.
        """
        held = [pkg for pkg in self.plan["packages"] if pkg.get("held")]
        self.assertEqual([pkg["id"] for pkg in held], [],
                         "the AUT-4 hold was ruled on 2026-12-24")
        for pkg in held:
            self.assertTrue(any("HELD" in carried for carried in pkg["carried"]),
                            f"{pkg['id']} is held and does not say why")
        p11 = next(pkg for pkg in self.plan["packages"] if pkg["id"] == "P11")
        self.assertFalse(p11.get("held"))
        self.assertNotIn("held at the call sites", p11["name"])
        self.assertTrue(any("HELD" in carried and "S2-P11-B" in carried
                            for carried in p11["carried"]),
                        "P11's carried items still say what was held and where "
                        "it landed")


class DefaultsTest(unittest.TestCase):
    def setUp(self):
        self.plan = load()

    def test_all_seven_defaults_are_present_and_numbered(self):
        items = [d["item"] for d in self.plan["defaults"]]
        self.assertEqual(items, list(range(1, 8)))

    def test_each_default_is_settled_and_a_change_gives_its_reason(self):
        for default in self.plan["defaults"]:
            with self.subTest(item=default["item"]):
                self.assertIn(default["settled"], ("adopted", "changed"))
                self.assertTrue(default["detail"])
                if default["settled"] == "changed":
                    self.assertTrue(default["reason"].strip(),
                                    "a changed default needs its reason")

    def test_the_defaults_the_plan_names_are_the_ones_planned(self):
        titles = {d["item"]: d["title"] for d in self.plan["defaults"]}
        self.assertIn("state service", titles[1].lower())
        self.assertIn("process", titles[6].lower())
        self.assertIn("key", titles[7].lower())


class DisjointnessTest(unittest.TestCase):
    def setUp(self):
        self.plan = load()
        self.units = all_units(self.plan)

    def test_no_new_file_belongs_to_two_units(self):
        seen = {}
        for unit in self.units:
            for path in unit["files"]:
                with self.subTest(path=path):
                    self.assertNotIn(path, seen,
                                     f"{path} is in {seen.get(path)} and {unit['id']}")
                    seen[path] = unit["id"]

    def test_no_table_belongs_to_two_packages(self):
        seen = {}
        for pkg in self.plan["packages"]:
            for table in pkg["tables"]:
                with self.subTest(table=table):
                    self.assertNotIn(table, seen,
                                     f"{table} is in {seen.get(table)} and {pkg['id']}")
                    seen[table] = pkg["id"]

    def test_only_one_package_touches_the_three_scope_files(self):
        owners = {}
        for unit in self.units:
            for path in unit["touches"]:
                with self.subTest(path=path):
                    self.assertNotIn(path, owners,
                                     f"{path} is touched by {owners.get(path)} "
                                     f"and {unit['id']}")
                    owners[path] = unit["id"]
        for path in SCOPE_FILES:
            self.assertEqual(owners.get(path), "P12", path)

    def test_a_touched_file_is_not_also_a_new_file(self):
        new = {path for unit in self.units for path in unit["files"]}
        touched = {path for unit in self.units for path in unit["touches"]}
        self.assertEqual(new & touched, set())


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.plan = load()
        self.owners = {}
        for unit in all_units(self.plan):
            for item in unit["acceptance"]:
                with self.subTest(item=item):
                    self.assertNotIn(item, self.owners,
                                     f"{item} is owned twice: {self.owners.get(item)} "
                                     f"and {unit['id']}")
                self.owners[item] = unit["id"]
        for item, step in self.plan["later"].items():
            self.owners[item] = step

    def test_the_floor_is_a_floor(self):
        """Every REQUIRED item is owned; the plan may own more (F1)."""
        plan = load()
        self.assertTrue(set(REQUIRED) <= set(plan["sources"]))

    def test_the_floor_is_owned(self):
        """F1: a floor, not an equality — a package may add an item."""
        self.assertTrue(set(REQUIRED) <= set(self.owners),
                        sorted(set(REQUIRED) - set(self.owners)))

    def test_every_owned_item_has_a_source(self):
        self.assertEqual(set(self.owners), set(self.plan["sources"]))

    def test_every_owner_is_a_unit_of_this_step_or_a_named_later_step(self):
        units = {unit["id"] for unit in all_units(self.plan)}
        for item, owner in self.owners.items():
            with self.subTest(item=item):
                self.assertTrue(owner in units or owner in LATER_STEPS,
                                f"{item} is owned by {owner}")

    def test_the_owners_map_matches_the_unit_lists(self):
        self.assertEqual(self.plan["owners"], self.owners)

    def test_a_need_names_a_known_unit_or_a_named_step(self):
        units = {unit["id"] for unit in all_units(self.plan)}
        for unit in all_units(self.plan):
            for need in unit["needs"]:
                with self.subTest(unit=unit["id"], need=need):
                    head = need.split(" ")[0]
                    self.assertTrue(head in units or head.startswith("S"),
                                    f"{unit['id']} needs {need!r}, which names nothing")


class OrderTest(unittest.TestCase):
    """F3: the composition order is computed from `needs`, and it is acyclic."""

    def setUp(self):
        self.plan = load()
        self.need = {unit["id"]: [n.split(" ")[0] for n in unit["needs"]]
                     for unit in all_units(self.plan)}

    def test_the_order_names_every_unit_once(self):
        order = self.plan["order"]
        self.assertEqual(sorted(order), sorted(self.need))
        self.assertEqual(len(order), len(set(order)))

    def test_every_need_comes_first(self):
        position = {name: index for index, name in enumerate(self.plan["order"])}
        for name, needs in self.need.items():
            for need in needs:
                if need in position:
                    with self.subTest(unit=name, need=need):
                        self.assertLess(position[need], position[name])

    def test_the_graph_is_acyclic(self):
        remaining = dict(self.need)
        done = set()
        while remaining:
            ready = [name for name, needs in remaining.items()
                     if all(need not in remaining for need in needs)]
            self.assertTrue(ready, f"cycle among {sorted(remaining)}")
            for name in ready:
                done.add(name)
                del remaining[name]
        self.assertEqual(done, set(self.need))

    def test_the_order_is_the_one_the_document_prints(self):
        doc = DOC.read_text(encoding="utf-8")
        printed = " -> ".join(f"`{name}`" for name in self.plan["order"])
        self.assertIn(printed, doc)


class ConsumerTest(unittest.TestCase):
    """C: every call a consumer is said to use exists on the frozen interface."""

    def test_every_named_call_exists(self):
        plan = load()
        self.assertTrue(plan["consumers"])
        for consumer, calls in plan["consumers"].items():
            self.assertTrue(calls, consumer)
            for name, method in calls:
                with self.subTest(consumer=consumer, call=f"{name}.{method}"):
                    self.assertIn(name, interfaces.INTERFACE_METHODS)
                    self.assertIn(method, interfaces.INTERFACE_METHODS[name])

    def test_the_consumers_the_step_names_are_there(self):
        plan = load()
        for consumer in ("S5 bar", "S7a governor", "S-PLN config and plans",
                         "S11-inc A/B", "S4 registry"):
            self.assertIn(consumer, plan["consumers"])


class DocumentTest(unittest.TestCase):
    """The rendered document says the same thing as the JSON."""

    def setUp(self):
        self.doc = DOC.read_text(encoding="utf-8")
        self.plan = load()

    def test_every_owned_item_is_a_row_of_the_matrix_with_its_owner(self):
        for item, owner in self.plan["owners"].items():
            pattern = re.compile(r"^\| `" + re.escape(item) + r"` \| `"
                                 + re.escape(owner) + r"` \|", re.M)
            self.assertTrue(pattern.search(self.doc),
                            f"{item} is owned by {owner} but the matrix does not say so")

    def test_every_package_heading_is_present(self):
        for pkg in self.plan["packages"]:
            self.assertIn("`%s` \u2014 " % pkg["id"], self.doc,
                          f"{pkg['id']} has no section")

    def test_the_document_explains_a_change_note(self):
        for needle in ("--note", "interface-freeze.json", "interface-notes",
                       "note_reason_missing"):
            self.assertIn(needle, self.doc)

    def test_the_document_says_what_the_check_cannot_stop(self):
        self.assertIn("What the check cannot stop", self.doc)

    def test_the_document_names_the_scope_gap_and_the_hold(self):
        self.assertIn("core/incidents.py", self.doc)
        self.assertIn("AUT-4", self.doc)
        self.assertIn("held", self.doc.lower())

    def test_the_document_states_what_is_not_in_the_step(self):
        for needle in ("S7a", "S5", "S6", "S4", "S-PLN", "S8"):
            self.assertIn(needle, self.doc)


if __name__ == "__main__":
    unittest.main()
