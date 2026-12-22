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
below is the list of items with the place each was written; it is the authority
the JSON is compared against, so an item cannot be dropped from both.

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

REQUIRED = {'ab-1-verdict-and-waiver-record': '4.3 S2 R24 (for S6)', 'aut-1-expired-grant-refused': '5 #1 (missing/expired grant refused)', 'aut-1-free-expression-refused': '4.3 S2 (AUT-1 R9)', 'aut-1-grant-passes-exactly-one-merge': '5 #1 (AUT-1, S2 leg)', 'aut-1-hold-releases-in-one-tick': '4.3 S2; 5 OM1-05/12', 'aut-1-hold-without-predicate-refused': '4.3 S2; 5 OM1-05/12', 'aut-1-non-gated-work-during-hold': '5 OM1-05/12 (AUT-1, S2/S7a)', 'aut-1-wrongly-marked-yours-released-with-reason': '5.1 AUT-1/AUT-7 row (AUT-1 R24)', 'aut-2-scope-edited-after-g0-not-approved': '4.3 S2; 5 #18', 'aut-2-scopes-imported-from-manifest': '4.3 S2; AUT-2 R20/R21', 'aut-2-ticket-text-never-a-directive': '5 R070 (AUT-2)', 'aut-2-transcript-creates-no-approval': '5 #18 (AUT-2)', 'aut-2-two-relays-same-name': '5.1 RUN-2/LED-3/AUT-2 row (relays)', 'aut-7-agent-supplied-measurement-refused': '4.3 S2; 5 OM1-15/16', 'aut-7-conditional-stays-open': '4.3 S2; 5 OM1-15/16', 'aut-7-one-result-for-every-candidate-refused': '4.3 S2; 5 OM1-15/16', 'aut-7-verbatim-rule-kept': "AUT-7 (the owner's rule is the acceptance text); 5 OM1-15/16", 'gov-5-missing-usage-is-unknown': '5.1 R076/I11 (GOV-5)', 'gov-6-cap-follows-readings': '4.3 S2; 5 #50 (GOV-6, S2 leg); 5.1 SoT D33', 'gov-6-corrupt-slot-row-held': '4.3 S2 (GOV-6: unreadable = held)', 'gov-6-killed-tree-frees-slot': '5.1 SoT D33 (GOV-6)', 'if-ab-record-shape': '4.3 S2 R24 (the A/B verdict and waiver record for S6); AB-1', 'if-cfg1-data-policy-field': '4.3 S2 R9; CFG-1; 5.1 SoT I14/Q3', 'if-freeze-hash': '4.3 S2 R24; 4.9', 'if-interfaces-and-signatures-frozen': '4.3 S2 R7/R9; 4.3a', 'if-state-vocabulary-closed': '4.3 S2 (R7 interface-first); LED-1 R6', 'led-1-agent-state-service-write-denied': '4.3 S2', 'led-1-anchor-prefix-rewrite-caught': '4.3 S2 R22; LED-1 R22', 'led-1-board-shows-ledger-after-restart': '5 #62 (LED-1, S2/S9)', 'led-1-failed-schema-change-old-release': '5.1 Neon R24 (LED-1 R24)', 'led-1-loop-state-moved-to-control': '4.3 S2; S2 scope files; LED-1', 'led-1-restore-drill': '4.3 S2; 3.4', 'led-1-restore-older-than-remote-write': '4.3 S2 R11', 'led-1-schema-version-refused': 'LED-1 R11', 'led-1-stale-revision-and-duplicate-event-refused': '4.3 S2; 5 #62; 5.1 R059/I2', 'led-2-24h-grant-from-fixture': '4.3 S2; 5 #60', 'led-2-change-on-ticket-a-leaves-b-valid': '5.1 Neon R24 (LED-1/LED-2 row)', 'led-2-stale-register-refused': '4.3 S2; 5 R9 (LED-2)', 'led-3-17-ticket-receipt-refused': '5 #23 (LED-3)', 'led-3-crlf-lf-one-hash': '5.1 RUN-2/LED-3 row (CRLF and LF give one hash)', 'led-3-differing-tree-receipt': '5 #16 (LED-3)', 'led-3-one-changed-byte-found': '5.1 RUN-2/LED-3 row (one changed byte)', 'led-3-spool-supplied-result-and-missing-field-refused': '4.3 S2 R11; 5.1 R087 (LED-3)', 'led-4-killed-after-write-one-row': '4.3 S2; 5.1 Neon R24 (LED-4)', 'led-4-m07-stub-and-raw-tool-drift': '5 #11 (LED-4)', 'led-6-copied-prompt-id-unattributed': '5.1 Neon R24 (LED-6)', 'led-6-governor-prompt-id-attribution': '4.3 S2 R20 (LED-6)', 'led-6-midturn-captured-count': '4.3 S2; 5 OM1-01', 'led-6-om1-pass-incomplete-reported': '5 OM1-01 (OM1 replay); S11-inc renders it', 'mrg-3-base-ref-test-in-b-run': '5.1 MRG-3/MRG-2 row R24', 'mrg-3-derived-file': '4.3 S2; 5 #45', 'mrg-3-eject-and-recompose': '4.3 S2; 5 #45', 'mrg-3-hand-resolved-conflict-named': 'S2 scope (added); 5.1 MRG-3/MRG-2', 'mrg-3-integration-run': '4.3 S2 R9 (integration CI run on the composed tree)', 'mrg-3-stale-head': '4.3 S2; 5 #45; 5.1 MRG-3', 'mrg-3-treadmill-replay': '4.3 S2 R15; 5 #45', 'mrg-3-union-without-run': '4.3 S2; 5 #45', 'sessions-imported-from-bootstrap': '4.3 S2 R21; 4.5', 'sto-2-expired-lease-living-child-held': '5.1 STO-2 row', 'sto-2-lease-past-end-pages': '5.1 STO-2 row R24; STO-2', 'sto-2-leftover-worktree-fails-close': '5 #55 (STO-2)', 'sto-2-reused-pid-not-alive': '5.1 STO-2 row R24', 'sto-2-second-remote-write-lease-refused': '4.3 S2; 5 #61; 5.1 SoT I4', 'sto-2-two-runs-one-lease': '5.1 STO-2 row (S2 leg)', 'sto-4-missing-store-not-no-incidents': 'S2 scope; S1b carry (STO-4)', 'sto-6-outbound-write-policy-pair': 'scope; 5.1 SoT I14/Q3 (S2 at GA)'}

WAVE_1 = ("S2-IF", "S2-MT", "S2-MT-CI")
PACKAGES = tuple("P%02d" % n for n in range(1, 13))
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

    def test_twelve_wave_2_packages_and_three_wave_1_lanes(self):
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
                    self.assertFalse(Path(ROOT / path).exists(),
                                     f"{pkg['id']} calls {path} new but it exists")
                    self.assertNotIn("\\", path)
                    self.assertTrue(
                        path.startswith(("core/", "harnesses/", "scripts/",
                                         "packages/")), path)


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

    def test_the_required_set_is_exactly_what_the_plan_lists(self):
        self.assertEqual(set(self.plan["sources"]), set(REQUIRED))
        self.assertEqual(set(self.owners), set(REQUIRED))

    def test_every_owner_is_a_unit_of_this_step(self):
        units = {unit["id"] for unit in all_units(self.plan)}
        for item, owner in self.owners.items():
            with self.subTest(item=item):
                self.assertIn(owner, units)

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
        for needle in ("--note", "interface-freeze.json", "note_reason_missing"):
            self.assertIn(needle, self.doc)

    def test_the_document_names_the_scope_gap(self):
        self.assertIn("core/incidents.py", self.doc)
        self.assertIn("AUT-4", self.doc)

    def test_the_document_states_what_is_not_in_the_step(self):
        for needle in ("S7a", "S5", "S6", "S4", "S-PLN", "S8"):
            self.assertIn(needle, self.doc)


if __name__ == "__main__":
    unittest.main()
