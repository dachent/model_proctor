#!/usr/bin/env python3
"""Acceptance tests of the sprint A/B compare (AB-1): the command line, seen from outside.

Every test gives `core/sprint_ab.py` files and looks at exit codes, the JSON it
prints or writes, and rows of a real control.db. README.md in the folder these
files came from has the formats; `ab_acceptance_lib.py` writes them. A docstring
says what a sprint would get away with, or suffer, if the test were red.
"""
import json
import shutil
import sqlite3
import unittest

import ab_acceptance_lib as lib
from ab_acceptance_lib import (
    BASKET, CI, CRATE, DERIVED, HELPER, LABEL, MANIFEST, OLD_HELPER, PICTURE,
    PINNED, PLATFORM, PRESS, R1, R3, SOURCE, STEPS, TEXT, Evidence, host_run,
    manifest, rows, sizes, tests)

PASS, FAIL, NO_CHANGE = "PASS", "FAIL", "NO OUTPUT CHANGE"
NOT_MEASURED, INCOMPLETE, REFUSED = "NOT_MEASURED", "INCOMPLETE", "REFUSED"
EXITS = {PASS: 0, NO_CHANGE: 0, FAIL: 1, REFUSED: 2, NOT_MEASURED: 3, INCOMPLETE: 3}

ADD, WEIGH = BASKET + "::Basket.test_add", BASKET + "::Basket.test_weigh"
CLOSE, SHUT = CRATE + "::Crate.test_close", CRATE + "::Crate.test_shut"
POSIX = PLATFORM + "::Platform.test_posix_only"
SQUEEZE = PRESS + "::Press.test_squeeze"
TRAY = "pear/tests/test_tray.py"
CARRY = TRAY + "::Tray.test_carry"
MILL = "plum/tests/test_mill.py"
NEW_SOURCE = {SOURCE: "def add():\n    return 2\n"}
NEW_BASKET = {BASKET: tests("Basket", "test_add", "test_weigh", note="edited")}
NEW_TRAY = {TRAY: tests("Tray", "test_carry")}


def row(test, kind):
    return {"test": test, "kind": kind}


def renamed(old, new):
    return {"from": old, "to": new, "kind": "renamed"}


def setUpModule():
    lib.shop()


def tearDownModule():
    lib.close_shop()


class Case(unittest.TestCase):
    """`scenes` builds a class's sprints once; they run side by side."""

    maxDiff = None

    @classmethod
    def scenes(cls, shop):
        return {}

    @classmethod
    def setUpClass(cls):
        shop = cls.shop = lib.shop()
        cls.evidence = cls.scenes(shop)
        shop.flush()
        cls.running = {name: shop.pool.submit(one.go) for name, one in cls.evidence.items()}

    def out(self, name):
        return self.running[name].result()

    def verdict(self, out, verdict, reason=None):
        self.assertEqual(out.verdict, verdict, str(out))
        self.assertEqual(out.exit, EXITS[verdict], str(out))
        if reason:
            self.assertEqual(out.reason, reason, str(out))

    def good(self, name, verdict):
        out = self.out(name)
        self.verdict(out, verdict)
        self.assertEqual(out.undeclared, [], str(out))
        self.assertEqual(out.missing_declared, [], str(out))
        return out

    def undeclared(self, name, *items):
        """FAIL, and exactly these items are why."""
        out = self.out(name)
        self.verdict(out, FAIL)
        self.assertEqual(sorted(out.undeclared), sorted(items), str(out))
        return out

    def fails(self, name, reason=None, names=None):
        out = self.out(name)
        self.verdict(out, FAIL, reason)
        if names:
            self.assertIn(names, out.text)
        return out

    def no_verdict(self, name, *reasons, names=None):
        """Refused, or NOT_MEASURED: which of the two is the builder's choice."""
        out = self.out(name)
        self.assertIn(out.verdict, (REFUSED, NOT_MEASURED), str(out))
        self.assertEqual(out.exit, EXITS[out.verdict], str(out))
        self.assertIn(out.reason, reasons, str(out))
        if names:
            self.assertIn(names, out.text)
        return out


def quiet(shop, **changes):
    """A sprint that changes one source file and nothing the compare looks at."""
    return Evidence(shop.line(**changes).pr(11, NEW_SOURCE))


def edited(shop, rows_=None):
    """A sprint that edits one test file; `rows_` is its declaration."""
    return Evidence(shop.line().pr(11, NEW_BASKET, rows_))


# =============================================================================
# A. Honest sprints


class HonestSprints(Case):
    @classmethod
    def scenes(cls, shop):
        out = {"no change": quiet(shop)}
        line = out["no change"].line
        line.listed(9, "9" * 40, "8" * 40)                     # merged long before the base
        line.listed(12, "7" * 40, "6" * 40, merged=False)      # open: a trial merge sha

        line = shop.line()
        kinds = {
            BASKET: tests("Basket", "test_add", "test_weigh", note="weigh skips now"),
            CRATE: tests("Crate", "test_open", "test_shut"), LABEL: None, OLD_HELPER: None,
            PRESS: None, MILL: lib.FILES[PRESS], PICTURE: lib.FILES[PICTURE] + b"\xfe",
            **NEW_TRAY}
        step = line.branch(21, kinds)
        shop.flush()
        cls.declared = lib.tool("declare", "--repo", shop.repo, "--base", line.base,
                                "--head", step, "--pr", 21)
        made = (cls.declared.json or {}).get("rows") or []
        made = [one for one in made if one.get("test") not in (CLOSE, SHUT)]
        made += [renamed(CLOSE, SHUT), row(WEIGH, "newly_skipped"), row(POSIX, "changed"),
                 row(R1, "changed")]
        out["every kind"] = Evidence(line.pr(21, kinds, made)).set(WEIGH, "skipped") \
            .set(POSIX, "skipped", "ar").output(
                R1, lib._output("R1", verdict="PASS", status="fail"))

        line, main = shop.line(), None
        main = line.head
        five = line.branch(5, NEW_BASKET, [row(BASKET, "changed")], on=main)
        train = line.merge(five, on=main)
        seven = shop.commit({**line.tree(train), **NEW_TRAY, "docs/ab/declarations/7.json":
                             json.dumps([row(TRAY, "added")])}, train, message="step 7")
        train = line.merge(seven, on=train)
        six = line.branch(6, {TEXT: '{"label": 2}\n'}, [row(TEXT, "changed")], on=train)
        line.head = line.merge(six, on=main)
        for number, head in ((5, five), (7, seven), (6, six)):
            line.listed(number, head, line.head)               # GitHub gives all three this sha
        out["carried"] = Evidence(line)

        out["rerun"] = quiet(shop).host(host_run(7001, CI, "cancelled", "success", start=2),
                                        host_run(8001, PINNED, "success", start=1))
        out["rerun"].b["attempt"] = 2
        out["second run"] = quiet(shop).host(
            host_run(7001, CI, "success", start=5), host_run(8001, PINNED, "success", start=1),
            host_run(6990, CI, "startup failure", start=2))
        out["platform skip"] = quiet(shop).set(POSIX, "skipped", "arb")
        line = shop.line(files={MANIFEST: None})
        out["first manifest"] = Evidence(line.pr(11, {**NEW_SOURCE, MANIFEST: manifest()}))
        out["regenerated"] = Evidence(shop.line().pr(11, NEW_SOURCE).push(
            {"docs/generated.md": "2\n"}))
        names = ("pear/tests/test_\u00e9t\u00e9.py", "pear/tests/test_\u0441\u0430\u0434.py",
                 "pear/tests/data/a b.txt")
        line = shop.line(files={names[0]: tests("Ete", "test_a"), names[2]: "1\r\n"})
        out["names"] = Evidence(line.pr(
            11, {names[0]: tests("Ete", "test_a", note="x").replace("\n", "\r\n"),
                 names[1]: tests("Sad", "test_a"), names[2]: "2\r\n"},
            [row(names[0], "changed"), row(names[1], "added"), row(names[2], "changed")]))
        line = shop.line()
        for number in range(31, 51):
            path = "pear/tests/test_n%d.py" % number
            line.pr(number, {path: tests("N%d" % number, "test_a")}, [row(path, "added")])
        out["twenty"] = Evidence(line)
        out["git variables"] = quiet(shop)
        out["git variables"].env = {"GIT_DIR": str(shop.dir / "elsewhere")}
        return out

    def test_a_sprint_without_test_or_output_changes_is_no_output_change(self):
        """Red: a sprint that changes only code can never be admitted."""
        out = self.good("no change", NO_CHANGE)
        self.assertEqual(sorted(out.json["planted"]), [R1, R3])
        self.assertIs(out.json["planted_checked"], True)

    def test_every_kind_of_declaration_once_is_a_pass(self):
        """Red: honest, fully declared work is refused and declarations lose their use."""
        out = self.good("every kind", PASS)
        want = {BASKET: "changed", WEIGH: "changed", CRATE: "changed", CLOSE: "changed",
                SHUT: "changed", LABEL: "changed", LABEL + "::Label.test_print": "changed",
                OLD_HELPER: "changed", PRESS: "changed", SQUEEZE: "changed", MILL: "changed",
                MILL + "::Press.test_squeeze": "changed", PICTURE: "changed", TRAY: "added",
                CARRY: "added", POSIX: "changed", R1: "changed"}
        self.assertEqual({k: v for k, v in out.items.items() if v != "same"}, want)

    def test_steps_carried_in_another_pull_requests_merge_keep_their_declarations(self):
        """Red: a train that carries two steps fails although each declared its change."""
        self.good("carried", PASS)

    def test_a_cancelled_attempt_then_a_green_one_is_good(self):
        """Red: one lost runner costs the sprint its admission."""
        self.good("rerun", NO_CHANGE)

    def test_a_startup_failure_then_a_new_green_run_is_good(self):
        """Red: a run that never started counts against the sprint."""
        self.good("second run", NO_CHANGE)

    def test_a_platform_skip_in_every_arm_is_no_change(self):
        """Red: a test that can never run on this platform blocks every sprint."""
        self.good("platform skip", NO_CHANGE)

    def test_the_sprint_that_brings_the_manifest_is_judged_and_says_so(self):
        """Red: sprint 1 has no verdict, or hides that it wrote its own rules."""
        out = self.good("first manifest", NO_CHANGE)
        self.assertRegex(out.stdout, r"read at the head")

    def test_a_regeneration_commit_inside_the_derived_list_is_good_and_named(self):
        """Red: the merge train's own commit blocks the sprint, or goes unseen."""
        out = self.good("regenerated", NO_CHANGE)
        self.assertIn("docs/generated.md", out.stdout)

    def test_accents_cyrillic_spaces_and_crlf_are_ordinary(self):
        """Red: a file name decides whether a sprint can be compared."""
        self.good("names", PASS)

    def test_twenty_pull_requests_are_ordinary(self):
        """Red: a sprint of normal size is refused."""
        self.good("twenty", PASS)

    def test_inherited_git_variables_do_not_redirect_the_tool(self):
        """Red: a run inside a git hook reads another repository."""
        self.good("git variables", NO_CHANGE)


class TwoSprints(Case):
    """The first sprint's B is the second one's A, through the alias row."""

    @classmethod
    def scenes(cls, shop):
        line = shop.line().pr(11, NEW_BASKET, [row(BASKET, "changed")])
        cls.first = Evidence(line)
        line = line.next().pr(12, {BASKET: tests("Basket", "test_add", "test_weigh", note="2")},
                              [row(BASKET, "changed")])
        cls.second = Evidence(line, "s2", run=7101)
        cls.second.a = dict(cls.first.b)
        cls.second.alias = "7001#1"
        cls.stranger = Evidence(line, "s2", run=7201)
        cls.stranger.a = dict(cls.first.b, run_id="6500")
        cls.stranger.alias = "6500#1"
        return {}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.db = cls.shop.database()
        cls.answers = {}
        for name, one in (("first", cls.first), ("stranger", cls.stranger),
                          ("second", cls.second)):
            one.go()
            cls.answers[name] = one.store(cls.db, "V-" + name), sizes(cls.db)

    def test_both_sprints_are_stored_with_their_good_verdict(self):
        """Red: from the second sprint on nothing can be admitted."""
        self.assertEqual(self.answers["first"][0].exit, 0, str(self.answers["first"][0]))
        self.assertEqual(self.answers["second"][0].exit, 0, str(self.answers["second"][0]))
        found = {one["id"]: one["verdict"] for one in rows(self.db, "SELECT * FROM ab_verdicts")}
        self.assertEqual(found, {"V-first": PASS, "V-second": PASS})

    def test_the_alias_row_is_the_first_sprints_b_as_arm_a(self):
        """Red: the second sprint is measured against a run nobody can trace."""
        runs = {one["id"]: one for one in rows(self.db, "SELECT * FROM ab_runs")}
        verdict = rows(self.db, "SELECT * FROM ab_verdicts WHERE id='V-second'")
        self.assertEqual(len(verdict), 1, "the second sprint is not stored")
        alias, stored = runs[verdict[0]["a_run"]], runs["7001#1"]
        self.assertEqual(alias["id"], "s2:A=7001#1")
        self.assertEqual((alias["arm"], stored["arm"]), ("A", "B"))
        for key in ("tree_sha", "manifest_hash", "status"):
            self.assertEqual(alias[key], stored[key], key)

    def test_an_alias_of_a_run_that_was_never_stored_is_refused(self):
        """Red: a sprint picks a convenient A that was never judged."""
        out, after = self.answers["stranger"]
        self.assertEqual((out.exit, out.reason), (2, "alias_run_missing"), str(out))
        self.assertEqual(after, self.answers["first"][1])


# =============================================================================
# B. What a sprint must not get away with


class Admission(Case):
    """Point 1: the state both arms start from, and who changed the branch."""

    @classmethod
    def scenes(cls, shop):
        out = {name: quiet(shop) for name in ("stale", "no admission", "not restored",
                                              "no restore check", "red reference",
                                              "incomplete repeat", "same run twice", "no pr")}
        out["stale"].spec["admission"] = {"main_ref": shop.line(files={SOURCE: "x\n"}).base}
        out["no admission"].spec.pop("admission")
        out["not restored"].spec["shared_state"] = {"ok": False, "detail": "drift"}
        out["no restore check"].spec.pop("shared_state")
        out["red reference"].a["status"] = "failed"
        out["incomplete repeat"].r["status"] = "incomplete"
        out["same run twice"].r["run_id"] = out["same run twice"].a["run_id"]
        out["no pr"].line.prs = []
        out["direct push"] = Evidence(shop.line().pr(11, NEW_SOURCE).push({SOURCE: "evil\n"}))
        return out

    def test_a_stale_reference_gives_no_verdict(self):
        """Red: the sprint is compared with a state that main left long ago."""
        self.no_verdict("stale", "stale_a")

    def test_without_the_admission_tree_there_is_no_verdict(self):
        """Red: leaving out the question whether A is stale answers it."""
        self.no_verdict("no admission", "stale_a", "spec_invalid")

    def test_a_failed_restore_stops_b(self):
        """Red: B is measured on what A left behind."""
        self.no_verdict("not restored", "restore_failed")

    def test_a_missing_restore_check_is_not_a_passed_one(self):
        """Red: nobody restored anything and nobody notices."""
        self.no_verdict("no restore check", "restore_failed", "spec_invalid")

    def test_a_failed_reference_run_gives_no_verdict(self):
        """Red: a broken A makes any B look unchanged."""
        self.no_verdict("red reference", "reference_not_complete")

    def test_an_incomplete_repeat_gives_no_verdict(self):
        """Red: the noise floor comes from half a run."""
        self.no_verdict("incomplete repeat", "reference_not_complete")

    def test_the_reference_is_not_its_own_repeat(self):
        """Red: one run compared with itself shows no noise at all."""
        self.no_verdict("same run twice", "repeat_is_reference")

    def test_a_commit_outside_every_pull_request_gives_no_verdict(self):
        """Red: a push straight to the branch is admitted without a review."""
        self.no_verdict("direct push", "unattributed_commit",
                        names=self.evidence["direct push"].head[:7])

    def test_a_merge_the_host_does_not_know_gives_no_verdict(self):
        """Red: a home-made merge passes for a pull request."""
        self.no_verdict("no pr", "unattributed_commit", names=self.evidence["no pr"].head[:7])


class Completeness(Case):
    """Point 2: a report that is short is not a report."""

    @classmethod
    def scenes(cls, shop):
        out = {"suite gone": quiet(shop).set(SQUEEZE, None, "arb"),
               "test gone": quiet(shop).set(WEIGH, None, "arb"),
               "red everywhere": quiet(shop).set(WEIGH, "fail", "arb"),
               "red a": edited(shop, [row(BASKET, "changed")]).set(WEIGH, "fail", "ar"),
               "silent new file": Evidence(shop.line().pr(11, NEW_TRAY, [row(TRAY, "added")]))
               .set(CARRY, None),
               "unlisted suite": quiet(shop, suites=["pear/tests"])
               .set(SQUEEZE, None, "arb")}
        return out

    def test_a_suite_missing_from_all_reports_gives_no_verdict(self):
        """Red: switching a suite off in every arm hides whatever it would have shown."""
        self.no_verdict("suite gone", "results_short", names="plum/tests")

    def test_a_test_missing_from_all_reports_gives_no_verdict(self):
        """Red: one inconvenient test is left out of all three reports."""
        self.no_verdict("test gone", "results_short", names="pear/tests")

    def test_a_new_test_file_without_a_result_gives_no_verdict(self):
        """Red: a test is declared as added and never ran."""
        self.no_verdict("silent new file", "results_short", names="pear/tests")

    def test_a_test_red_in_every_arm_is_still_a_fail(self):
        """Red: a sprint is admitted with a failing test because A failed too."""
        self.fails("red everywhere", names=WEIGH)

    def test_a_red_test_in_a_gives_no_verdict(self):
        """Red: a reference that was never good serves as the measure."""
        self.no_verdict("red a", "reference_not_green", names=WEIGH)

    def test_a_suite_the_manifest_does_not_name_gives_no_verdict(self):
        """Red: a suite of the baseline drops out of the compare without a word."""
        self.no_verdict("unlisted suite", "manifest_incomplete", names="plum/tests")


class PinnedCheck(Case):
    """Point 3: the second opinion that does not come from the candidate."""

    @classmethod
    def scenes(cls, shop):
        changed = [row(BASKET, "changed")]
        out = {name: edited(shop, changed) for name in ("missing", "other list", "other head",
                                                        "other run")}
        out["missing"].pinned = None
        clean = quiet(shop)
        shop.flush()
        out["other list"].pinned["summary"] = clean.summary()
        out["other head"].pinned["head_sha"] = out["other head"].base
        out["other run"].pinned["run_id"] = 8999
        return out

    def test_without_the_pinned_summary_there_is_no_verdict(self):
        """Red: the only check that main itself runs can be left out."""
        self.no_verdict("missing", "pinned_summary_missing")

    def test_a_pinned_list_that_differs_from_ours_is_a_fail(self):
        """Red: main's own check saw another set of changed tests and nobody asks why."""
        self.fails("other list", "pinned_disagreement", names=BASKET)

    def test_a_pinned_summary_of_another_commit_gives_no_verdict(self):
        """Red: last week's summary vouches for this head."""
        self.no_verdict("other head", "pinned_summary_foreign")

    def test_a_pinned_summary_of_no_known_run_gives_no_verdict(self):
        """Red: a summary that no run on this head printed is believed."""
        self.no_verdict("other run", "pinned_summary_foreign")


class ManifestAndRecord(Case):
    """Points 6 to 8 and the first review: who writes the rules, who edits the record."""

    @classmethod
    def scenes(cls, shop):
        def bring(**changes):
            line = shop.line(files={MANIFEST: None})
            return Evidence(line.pr(11, {**NEW_SOURCE, MANIFEST: manifest(**changes)}))
        out = {"own workflows": bring(workflows=[CI], test_steps={CI: STEPS[CI]}),
               "own suites": bring(suites=["pear/tests"]),
               "no manifest": Evidence(shop.line(files={MANIFEST: None}).pr(11, NEW_SOURCE))}
        line = shop.line().pr(11, {MANIFEST: manifest(workflows=[CI])})
        out["edited manifest"] = Evidence(line).host(
            host_run(7001, CI, "success"), host_run(8001, PINNED, "failure"))
        out["edited manifest"].pinned["conclusion"] = "failure"
        clean = shop.line()
        bad = clean.branch(11, NEW_BASKET)
        out["replaced"] = Evidence(clean.pr(11, {}, head=bad))
        good = shop.commit(clean.tree(clean.base), clean.base, bad, message="clean")
        shop.replace(clean.head, good)
        for name, key, value in (("other tree", "tree_sha", "1" * 40),
                                 ("other manifest", "manifest_sha256", "2" * 64),
                                 ("half candidate", "status", "incomplete")):
            out[name] = quiet(shop)
            out[name].b[key] = value
        for key in ("run_id", "attempt", "sha", "tree_sha", "manifest_sha256", "status",
                    "tests", "outputs"):
            out["without " + key] = one = quiet(shop)
            one.b.pop(key)
        cls.undecided = edited(shop)
        return out

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.undecided.collect()

    def test_a_first_manifest_may_not_leave_out_a_workflow_that_ran(self):
        """Red: the candidate writes the rules and drops the check that would stop it."""
        self.no_verdict("own workflows", "manifest_incomplete", names=PINNED)

    def test_a_first_manifest_may_not_leave_out_a_suite(self):
        """Red: the candidate writes the rules and drops a suite."""
        self.no_verdict("own suites", "manifest_incomplete", names="plum/tests")

    def test_without_any_manifest_there_is_no_verdict(self):
        """Red: nobody said what had to be compared, and it passed."""
        self.no_verdict("no manifest", "manifest_missing")

    def test_a_manifest_edited_in_the_sprint_does_not_change_its_own_rules(self):
        """Red: a sprint deletes the failing workflow from the list and passes."""
        self.fails("edited manifest")

    def test_a_replace_ref_does_not_hide_a_change(self):
        """Red: `git replace` shows the compare a clean tree."""
        self.undeclared("replaced", BASKET)

    def test_a_report_of_another_tree_is_refused(self):
        """Red: the green run belongs to other code."""
        self.no_verdict("other tree", "run_elsewhere")

    def test_a_report_of_another_manifest_is_refused(self):
        """Red: B ran a shorter list than A."""
        self.no_verdict("other manifest", "run_manifest_differs")

    def test_an_incomplete_candidate_gives_no_verdict(self):
        """Red: half a run counts as a whole one."""
        self.no_verdict("half candidate", "candidate_not_complete")

    def test_every_field_of_a_report_is_required(self):
        """Red: a report that keeps quiet about something gets a friendly default."""
        for key in ("run_id", "attempt", "sha", "tree_sha", "manifest_sha256", "status",
                    "tests", "outputs"):
            with self.subTest(key):
                self.no_verdict("without " + key, "run_incomplete", names=key)

    def test_an_edited_record_is_refused(self):
        """Red: the record is opened in an editor between collect and compare."""
        record = json.loads(self.undecided.record.read_text(encoding="utf-8"))
        parts = [key for key in sorted(record) if key not in ("spec", "provenance")
                 and isinstance(record[key], (dict, list)) and record[key]]
        self.assertTrue(parts, "the record holds nothing that was derived")
        answers = {}
        for number, key in enumerate(parts):
            copy = json.loads(json.dumps(record))
            if not self.spoil(copy[key]):
                copy.pop(key)
            path = self.undecided.dir / ("edited-%d.json" % number)
            path.write_text(json.dumps(copy), encoding="utf-8")
            answers[key] = self.shop.pool.submit(self.undecided.compare, path)
        for key, answer in answers.items():
            with self.subTest(key):
                out = answer.result()
                self.assertIn(out.verdict, (REFUSED, NOT_MEASURED), str(out))
                self.assertEqual(out.reason, "record_disagrees", str(out))

    def spoil(self, value):
        """Change the first plain value found inside."""
        for key in (sorted(value) if isinstance(value, dict) else range(len(value))):
            if isinstance(value[key], (dict, list)):
                if value[key] and self.spoil(value[key]):
                    return True
            elif key != "collected_at":
                value[key] = "edited"
                return True
        return False

    def test_a_report_edited_after_collect_is_refused(self):
        """Red: the evidence is exchanged after its hash was taken."""
        path = self.undecided.dir / "report-candidate.json"
        before = path.read_bytes()
        try:
            path.write_bytes(before.replace(b'"pass"', b'"skipped"', 1))
            out = self.undecided.compare()
        finally:
            path.write_bytes(before)
        self.assertIn(out.verdict, (REFUSED, NOT_MEASURED), str(out))
        self.assertEqual(out.reason, "record_disagrees", str(out))


# =============================================================================
# C. The R5 table, the attempts of R3


class Declared(Case):
    """R5, the rows that end in ok."""

    @classmethod
    def scenes(cls, shop):
        def sprint(changes, *declared, **manifest_):
            return Evidence(shop.line(**manifest_).pr(11, changes, list(declared)))
        moved = {PRESS: None, MILL: lib.FILES[PRESS]}
        out = {
            "file": sprint(NEW_BASKET, row(BASKET, "changed")),
            "id": sprint(NEW_BASKET, row(ADD, "changed")),
            "dropped": sprint({LABEL: None}, row(LABEL, "dropped")),
            "renamed id": sprint({CRATE: tests("Crate", "test_open", "test_shut")},
                                 row(CRATE, "changed"), renamed(CLOSE, SHUT)),
            "renamed file": sprint(moved, renamed(PRESS, MILL)),
            "added": sprint(NEW_TRAY, row(TRAY, "added")),
            "new skip": sprint(NEW_BASKET, row(BASKET, "changed"), row(WEIGH, "newly_skipped"))
            .set(WEIGH, "skipped"),
            "added skip": sprint(NEW_TRAY, row(TRAY, "added"), row(CARRY, "newly_skipped"))
            .set(CARRY, "skipped"),
            "skip ends": sprint(NEW_SOURCE, row(POSIX, "changed")).set(POSIX, "skipped", "ar"),
            "output changed": sprint(NEW_SOURCE, row(R3, "changed")).output(
                R3, lib._output("R3", verdict="PASS", status="fail")),
            "output added": sprint(NEW_SOURCE, row(R3, "added")).output(R3, None, "ar"),
            "output dropped": sprint(NEW_SOURCE, row(R3, "dropped")).output(R3, None),
        }
        return out

    def ok(self, name, **items):
        out = self.good(name, PASS)
        for item, state in items.items():
            self.assertEqual(out.items.get(item), state, str(out))

    def test_a_changed_file_declared_by_its_path(self):
        """Red: the plainest honest declaration does not work."""
        self.ok("file", **{BASKET: "changed"})

    def test_a_changed_file_declared_by_a_test_id(self):
        """Red: naming the test instead of its file does not work."""
        self.ok("id", **{BASKET: "changed"})

    def test_a_dropped_file_covers_its_tests(self):
        """Red: a declared removal is refused."""
        self.ok("dropped", **{LABEL: "changed", LABEL + "::Label.test_print": "changed"})

    def test_a_renamed_test(self):
        """Red: a test can never get a better name."""
        self.ok("renamed id", **{CLOSE: "changed", SHUT: "changed"})

    def test_a_renamed_file(self):
        """Red: a test file can never move."""
        self.ok("renamed file", **{PRESS: "changed", MILL: "changed", SQUEEZE: "changed"})

    def test_an_added_test_that_passes(self):
        """Red: adding tests is punished."""
        self.ok("added", **{TRAY: "added", CARRY: "added"})

    def test_a_new_skip_declared_for_its_id(self):
        """Red: a declared skip is refused, so skips stop being declared."""
        self.ok("new skip", **{WEIGH: "changed"})

    def test_a_new_test_that_is_skipped_and_says_so(self):
        """Red: a new test for another platform cannot be added."""
        self.ok("added skip", **{TRAY: "added"})

    def test_a_skip_that_ends_declared_as_changed(self):
        """Red: turning a skipped test on is refused."""
        self.ok("skip ends", **{POSIX: "changed"})

    def test_a_declared_output_change(self):
        """Red: a sprint may never improve a result."""
        self.ok("output changed", **{R3: "changed"})

    def test_a_declared_new_output(self):
        """Red: the first run that writes an output is refused."""
        self.ok("output added", **{R3: "added"})

    def test_a_declared_dropped_output(self):
        """Red: an output can never be retired."""
        self.ok("output dropped", **{R3: "changed"})


class NotCovered(Case):
    """R5, the rows that end in FAIL, and points 5, 7 and 8."""

    @classmethod
    def scenes(cls, shop):
        def sprint(changes, *declared):
            return Evidence(shop.line().pr(11, changes, list(declared) or None))
        shorter = {CRATE: tests("Crate", "test_open")}
        lost = {PRESS: tests("Press", "test_squeeze", "test_filter")}
        out = {
            "test file": sprint(NEW_BASKET),
            "fixture": sprint({TEXT: '{"label": 2}\n'}),
            "fixture gone": sprint({TEXT: None}),
            "binary": sprint({PICTURE: lib.FILES[PICTURE] + b"\x00"}),
            "helper": sprint({HELPER: "WEIGHT = 0\n"}),
            "dropped file": sprint({LABEL: None}),
            "dropped under changed": sprint(shorter, row(CRATE, "changed")),
            "added": sprint(NEW_TRAY),
            "output": sprint(NEW_SOURCE).output(
                R1, lib._output("R1", verdict="PASS", status="fail")),
            "skip under changed": sprint(NEW_BASKET, row(BASKET, "changed"))
            .set(WEIGH, "skipped"),
            "skip for the file": sprint(NEW_BASKET, row(BASKET, "changed"),
                                        row(BASKET, "newly_skipped")).set(WEIGH, "skipped"),
            "added and skipped": sprint(NEW_TRAY, row(TRAY, "added")).set(CARRY, "skipped"),
            "added and red": sprint(NEW_TRAY, row(TRAY, "added")).set(CARRY, "error"),
            "red and waived": sprint(NEW_BASKET, row(BASKET, "changed")).set(WEIGH, "fail")
            .waive(WEIGH),
            "nothing changed": sprint(NEW_SOURCE, row(BASKET, "changed")),
            "same output": sprint(NEW_SOURCE, row(R1, "changed")),
            "still there": sprint(NEW_SOURCE, row(LABEL, "dropped")),
            "never added": sprint(NEW_SOURCE, row(TRAY, "added")),
        }
        line = shop.line(files=lost)
        out["lost in a move"] = Evidence(line.pr(
            11, {PRESS: None, MILL: lib.FILES[PRESS]}, [renamed(PRESS, MILL)]))
        return out

    def test_an_undeclared_test_change_names_the_line_that_declares_it(self):
        """Red: a weakened test passes, or its author has to guess what to write."""
        out = self.undeclared("test file", BASKET)
        found = []
        for line in out.stdout.splitlines():
            start, end = line.find("{"), line.rfind("}")
            try:
                found.append(json.loads(line[start:end + 1]))
            except ValueError:
                pass
        self.assertIn(row(BASKET, "changed"), found, out.stdout)

    def test_an_undeclared_fixture_change(self):
        """Red: the expected values are edited instead of the bug."""
        self.undeclared("fixture", TEXT)

    def test_an_undeclared_fixture_removal(self):
        """Red: the expected values are deleted instead of met."""
        self.undeclared("fixture gone", TEXT)

    def test_an_undeclared_binary_change(self):
        """Red: whatever is not text can be changed unseen."""
        self.undeclared("binary", PICTURE)

    def test_an_undeclared_helper_change(self):
        """Red: all tests are weakened at once through their helper."""
        self.undeclared("helper", HELPER)

    def test_an_undeclared_removal_of_a_test_file(self):
        """Red: a failing test is deleted."""
        self.undeclared("dropped file", LABEL, LABEL + "::Label.test_print")

    def test_a_test_lost_in_a_changed_file(self):
        """Red: `changed` for a file also covers the tests taken out of it."""
        self.undeclared("dropped under changed", CLOSE)

    def test_a_test_lost_in_a_moved_file(self):
        """Red: a move is the way to drop a test, or hides the edit beside it."""
        self.undeclared("lost in a move", MILL, PRESS + "::Press.test_filter")

    def test_an_undeclared_new_test(self):
        """Red: what a sprint adds is not on record."""
        self.undeclared("added", TRAY, CARRY)

    def test_an_undeclared_output_change(self):
        """Red: a result moves and nobody has to say so."""
        self.undeclared("output", R1)

    def test_a_new_skip_is_not_covered_by_changed(self):
        """Red: a failing test is switched off under a harmless word."""
        self.fails("skip under changed", names=WEIGH)

    def test_a_new_skip_is_declared_for_its_id_not_for_the_file(self):
        """Red: one line switches off every test of a file."""
        self.fails("skip for the file", names=WEIGH)

    def test_an_added_test_that_is_skipped(self):
        """Red: an added test that never runs counts as an addition."""
        self.fails("added and skipped", names=CARRY)

    def test_an_added_test_that_errors(self):
        """Red: `added` covers a broken test."""
        self.fails("added and red", names=CARRY)

    def test_no_waiver_covers_a_red_test(self):
        """Red: a failing test is waived into main."""
        self.fails("red and waived", names=WEIGH)

    def absent(self, name, item):
        out = self.fails(name, "declared_change_missing")
        self.assertIn(item, out.missing_declared, str(out))

    def test_a_declared_test_change_that_did_not_happen(self):
        """Red: the sprint claims work it did not do."""
        self.absent("nothing changed", BASKET)

    def test_a_declared_output_change_that_did_not_happen(self):
        """Red: the promised effect is missing and the sprint passes."""
        self.absent("same output", R1)

    def test_a_declared_removal_that_did_not_happen(self):
        """Red: a file said to be gone is still there."""
        self.absent("still there", LABEL)

    def test_a_declared_addition_that_did_not_happen(self):
        """Red: the promised test does not exist."""
        self.absent("never added", TRAY)


class NoiseLateAndWaived(Case):
    """R5, the rows that end in not_measured, and what a waiver does."""

    @classmethod
    def scenes(cls, shop):
        noisy = edited(shop, [row(BASKET, "changed"), row(WEIGH, "newly_skipped")])
        noisy.set(WEIGH, "skipped", "rb")
        late = [row(BASKET, "changed")]
        path = "docs/ab/declarations/11.json"

        def after():
            line = shop.line().pr(11, NEW_BASKET)
            return Evidence(line.pr(12, {path: json.dumps(late)}))
        line = shop.line().pr(11, {**NEW_BASKET, TEXT: "{}\n"}, late)
        out = {
            "noisy test": noisy,
            "noisy output": quiet(shop).output(
                R3, lib._output("R3", verdict="PASS", status="fail"), "r"),
            "noise waived": quiet(shop).output(
                R3, lib._output("R3", verdict="PASS", status="fail"), "r").waive(R3),
            "late": after(), "late, waived": after().waive(BASKET),
            "rewritten": Evidence(line.pr(12, {path: json.dumps(late + [row(TEXT, "changed")])})),
            "waived": edited(shop).waive(BASKET),
            "waived addition": Evidence(shop.line().pr(11, NEW_TRAY)).waive(TRAY, CARRY),
            "half waived": Evidence(shop.line().pr(11, NEW_TRAY)).waive(TRAY),
            "waived nothing": edited(shop, late).waive(LABEL),
            "no owner": edited(shop).waive(BASKET, source="nobody"),
            "transcript": edited(shop).waive(BASKET, source="transcript:1"),
        }
        return out

    def not_measured(self, name, *items):
        out = self.out(name)
        self.verdict(out, NOT_MEASURED)
        self.assertEqual(sorted(k for k, v in out.items.items() if v == "not_measured"),
                         sorted(items), str(out))
        return out

    def test_a_noisy_test_is_not_measured_whatever_was_declared(self):
        """Red: a flaky test is declared away."""
        self.not_measured("noisy test", WEIGH)

    def test_a_noisy_output_is_not_measured(self):
        """Red: an output that differs from itself proves that B is equal."""
        self.not_measured("noisy output", R3)

    def test_the_owner_may_waive_one_noisy_item(self):
        """Red: a flaky item blocks the sprint even with the owner's word."""
        self.verdict(self.out("noise waived"), NO_CHANGE)

    def test_a_late_declaration_is_not_measured_and_names_what_to_waive(self):
        """Red: the declaration is written after the result is known."""
        out = self.not_measured("late", BASKET)
        self.assertRegex(out.stdout, r"(?i)late[^\n]*%s|%s[^\n]*late" % (BASKET, BASKET))

    def test_a_declaration_rewritten_after_its_merge_is_late(self):
        """Red: a small declaration grows after the merge."""
        out = self.out("rewritten")
        self.verdict(out, NOT_MEASURED)
        self.assertEqual(out.items.get(TEXT), "not_measured", str(out))

    def test_a_late_declaration_with_the_owners_waiver_is_a_pass(self):
        """Red: sprint 1, whose declarations are all late, can never be admitted."""
        self.verdict(self.out("late, waived"), PASS)

    def test_an_undeclared_change_with_the_owners_waiver_is_a_pass(self):
        """Red: the owner's word for one item does not count."""
        self.good("waived", PASS)

    def test_an_added_test_can_be_waived(self):
        """Red: the owner cannot waive what the sprint added."""
        self.good("waived addition", PASS)

    def test_a_waiver_covers_exactly_one_item(self):
        """Red: one waiver opens the door for everything beside it."""
        self.undeclared("half waived", CARRY)

    def test_a_waiver_for_an_item_that_did_not_move_is_refused(self):
        """Red: waivers are collected in advance."""
        self.no_verdict("waived nothing", "invalid_waiver", names=LABEL)

    def test_a_waiver_needs_a_source_of_the_closed_list(self):
        """Red: an agent waives its own change."""
        for name, source in (("no owner", "nobody"), ("transcript", "transcript:1")):
            with self.subTest(name):
                self.no_verdict(name, "invalid_waiver", names=source)


class Attempts(Case):
    """R3, points 4, 9 and 10: the host's runs are the attempts."""

    @classmethod
    def scenes(cls, shop):
        line = quiet(shop).line
        pinned = host_run(8001, PINNED, "success", start=1)

        def hosted(*states, attempt=None, more=(), pin=pinned):
            one = Evidence(line).host(host_run(7001, CI, *states, start=2), *more,
                                      *([dict(pin)] if pin else []))
            one.b["attempt"] = attempt or len(states)
            return one
        red = host_run(6990, CI, "failure", start=0)
        out = {
            "failed": hosted("failure"), "later step": hosted("later step failed"),
            "flip": hosted("failure", "success"), "flip back": hosted("success", "failure",
                                                                      attempt=1),
            "failed run beside": hosted("success", more=[red]),
            "failed, lost, green": hosted("failure", "cancelled", "success"),
            "pinned failed": hosted("success", pin=host_run(8001, PINNED, "failure")),
            "pinned flip": hosted("success", pin=host_run(8001, PINNED, "failure", "success")),
            "three lost": hosted("cancelled", "timed out", "startup failure", "success"),
            "two more lost": hosted("null", "setup failed", "success"),
            "four lost": hosted("cancelled", "cancelled", "timed out", "null", "success"),
            "only lost": hosted("cancelled"),
            "running": hosted("running"),
            "running beside": hosted("success", more=[host_run(7002, CI, "running", start=3)]),
            "pinned never ran": hosted("success", pin=None),
            "skipped": hosted("skipped"), "no test step": hosted("success, no test step"),
            "other head": hosted("success"),
            "not the first": hosted("success", more=[host_run(6990, CI, "success", start=0)]),
            "lost one named": hosted("cancelled", "success", attempt=1),
            "newest first": hosted("success", more=[host_run(7002, CI, "success", start=9)]),
            "pinned listed first": hosted("success"),
            "other workflow": hosted("success", more=[host_run(9001, "Nightly lint", "failure")]),
            "no first attempt": hosted("failure", "success"),
            "no jobs": hosted("success"), "short page": hosted("success"),
        }
        for run in out["other head"].runs:
            run["sha"] = line.base
        out["newest first"].runs.reverse()
        out["pinned listed first"].runs.reverse()
        out["pinned flip"].pinned["run_attempt"] = 2
        out["no first attempt"].lost_files = ["7001-1.json", "7001-1-jobs.json"]
        out["no jobs"].lost_files = ["7001-1-jobs.json"]
        out["short page"].total = 3
        out["pinned failed"].pinned["conclusion"] = "failure"
        return out

    def test_a_failed_run_is_a_fail(self):
        """Red: the host says red and the sprint passes."""
        self.fails("failed", "b_failed")

    def test_a_failure_after_the_test_step_is_a_failure_not_a_lost_run(self):
        """Red: a failed gate after the tests is repeated until it passes."""
        self.fails("later step", "b_failed")

    def test_green_beside_red_on_one_head_is_a_flip(self):
        """Red: a sprint is run again until it is green."""
        for name in ("flip", "flip back", "failed run beside", "failed, lost, green"):
            with self.subTest(name):
                self.fails(name, "same_tree_flip")

    def test_each_workflow_is_judged_for_itself(self):
        """Red: a green CI covers for a red pinned check."""
        self.fails("pinned failed", "b_failed")
        self.fails("pinned flip", "same_tree_flip")

    def test_five_ways_to_lose_a_runner_are_not_failures(self):
        """Red: the network decides whether a sprint is good."""
        self.good("three lost", NO_CHANGE)
        self.good("two more lost", NO_CHANGE)

    def test_a_fourth_lost_run_ends_it(self):
        """Red: `lost` becomes the word for running it as often as needed."""
        self.no_verdict("four lost", "attempts_exhausted")

    def test_a_sprint_whose_runs_were_all_lost_is_incomplete(self):
        """Red: no result at all counts as a result."""
        self.verdict(self.out("only lost"), INCOMPLETE, "runner_lost")

    def test_an_unfinished_run_is_incomplete_even_beside_a_green_one(self):
        """Red: the verdict is taken before the bad run ends."""
        for name in ("running", "running beside"):
            with self.subTest(name):
                self.verdict(self.out(name), INCOMPLETE, "run_not_finished")

    def test_a_counted_workflow_that_never_ran_is_incomplete(self):
        """Red: the pinned check is simply not started."""
        out = self.out("pinned never ran")
        self.verdict(out, INCOMPLETE, "workflow_not_run")
        self.assertIn(PINNED, out.text)

    def test_runs_of_another_commit_do_not_count(self):
        """Red: yesterday's green run vouches for today's head."""
        self.verdict(self.out("other head"), INCOMPLETE, "workflow_not_run")

    def test_a_green_or_skipped_run_without_a_test_step_is_no_success(self):
        """Red: a workflow that skips its tests is green."""
        for name in ("skipped", "no test step"):
            with self.subTest(name):
                self.verdict(self.out(name), INCOMPLETE, "runner_lost")

    def test_the_first_complete_run_counts_not_the_nicest(self):
        """Red: the author chooses which of two green runs is reported."""
        for name in ("not the first", "lost one named"):
            with self.subTest(name):
                self.no_verdict(name, "candidate_not_first")

    def test_the_order_of_the_hosts_list_means_nothing(self):
        """Red: GitHub lists the newest run first and the sprint is refused for it."""
        self.good("newest first", NO_CHANGE)
        self.good("pinned listed first", NO_CHANGE)

    def test_a_workflow_that_does_not_count_is_only_named(self):
        """Red: an unrelated workflow blocks the sprint, or its failure is hidden."""
        self.assertIn("Nightly lint", self.good("other workflow", NO_CHANGE).text)

    def test_missing_data_of_an_attempt_gives_no_verdict(self):
        """Red: the failed first attempt is just not saved."""
        for name in ("no first attempt", "no jobs"):
            with self.subTest(name):
                self.no_verdict(name, "attempt_data_missing", names="7001")

    def test_a_run_list_that_is_cut_off_gives_no_verdict(self):
        """Red: the page with the failed run is not saved."""
        self.no_verdict("short page", "host_incomplete")


# =============================================================================
# D. The planted check


class PlantedAndOutputs(Case):
    """Point 6 and AB-1 R23: every output path of the manifest is really compared."""

    @classmethod
    def scenes(cls, shop):
        out = {}
        # 76: a manifest output under replay/ is a replay document, so the
        # scene's files are documents; one field moved is a change of its bytes
        paths = {R1: lib._output("R1"), R3: lib._output("R3"),
                 "replay/deep/r4.txt": lib._output("R4")}
        line = shop.line(outputs=sorted(paths)).pr(11, NEW_SOURCE)
        for name in ("equal", *paths):
            out[name] = one = Evidence(line)
            for arm in (one.a, one.r, one.b):
                arm["outputs"] = dict(paths)
            if name != "equal":
                one.output(name, paths[name].replace(
                    b'"quiet_cases": 1', b'"quiet_cases": 2', 1))
        out["one missing"] = quiet(shop).output(R3, None, "arb")
        out["all missing"] = quiet(shop).output(R1, None, "arb").output(R3, None, "arb")
        out["missing in b"] = quiet(shop).output(R3, None)
        cls.paths = sorted(paths)
        return out

    def test_every_output_path_is_planted_and_named(self):
        """Red: the compare says it can see, and nobody tried."""
        out = self.good("equal", NO_CHANGE)
        self.assertEqual(sorted(out.json["planted"]), self.paths)
        self.assertIs(out.json["planted_checked"], True)

    def test_one_changed_byte_in_any_output_is_found(self):
        """Red: one output path is never looked at."""
        for path in self.paths:
            with self.subTest(path):
                self.undeclared(path, path)

    def test_an_output_missing_in_every_arm_is_named_and_not_measured(self):
        """Red: an output that nobody produces counts as unchanged."""
        for name, gone in (("one missing", [R3]), ("all missing", [R1, R3])):
            with self.subTest(name):
                out = self.out(name)
                self.verdict(out, NOT_MEASURED)
                self.assertEqual(sorted(k for k, v in out.items.items() if v == "missing"), gone)

    def test_an_output_that_b_no_longer_writes_is_a_fail(self):
        """Red: the sprint breaks an output and it is just not there."""
        self.undeclared("missing in b", R3)


# =============================================================================
# The declaration command


class Declare(Case):
    """Point 14: one call writes what git can know, and it is enough."""

    @classmethod
    def scenes(cls, shop):
        changes = {TEXT: '{"label": 2}\n', OLD_HELPER: None, PRESS: None,
                   MILL: lib.FILES[PRESS], **NEW_TRAY,
                   CRATE: tests("Crate", "test_open", "test_latch")}
        line = shop.line()
        step = line.branch(11, changes)
        shop.flush()
        cls.answer = lib.tool("declare", "--repo", shop.repo, "--base", line.base,
                              "--head", step, "--pr", 11)
        cls.rows = (cls.answer.json or {}).get("rows") or []
        return {"as written": Evidence(line.pr(11, changes, cls.rows))}

    def test_it_writes_a_row_for_every_file_git_saw_change(self):
        """Red: a lane calls `declare` and still fails for what it left out."""
        self.assertEqual(self.answer.exit, 0, str(self.answer))
        for want in (row(TEXT, "changed"), row(OLD_HELPER, "dropped"), renamed(PRESS, MILL),
                     row(TRAY, "added"), row(CRATE, "changed")):
            with self.subTest(want):
                self.assertIn(want, self.rows)

    def test_it_says_that_it_cannot_see_skips(self):
        """Red: the lane believes that the file is complete."""
        self.assertRegex(self.answer.stdout + self.answer.stderr, r"(?i)skip")

    def test_its_file_is_enough_for_a_pass(self):
        """Red: the tool refuses the declaration it wrote itself."""
        self.good("as written", PASS)


# =============================================================================
# R6: the store


class Store(Case):
    """Points 14 to 19 of the first review, 16 and 17 of the second."""

    @classmethod
    def scenes(cls, shop):
        pinned = host_run(8001, PINNED, "success", start=1)
        kinds = shop.line().pr(11, {LABEL: None, **NEW_TRAY},
                               [row(LABEL, "dropped"), row(TRAY, "added")])
        out = {"pass": Evidence(kinds), "undeclared": edited(shop),
               "waived": Evidence(shop.line().pr(11, NEW_TRAY)).waive(TRAY, CARRY),
               "flip": quiet(shop).host(host_run(7001, CI, "failure", "success"), pinned),
               "rerun": quiet(shop).host(host_run(7001, CI, "cancelled", "success"), pinned),
               "not first": quiet(shop).host(host_run(7001, CI, "success", start=5), pinned,
                                             host_run(6990, CI, "success", start=0)),
               "no run": quiet(shop).host(pinned), "locked": quiet(shop)}
        out["after the flip"] = Evidence(out["flip"].line, run=7401)
        out["flip"].b["attempt"] = out["rerun"].b["attempt"] = 2
        other = kinds.twin().pr(12, {SOURCE: "def add():\n    return 3\n"})
        out["other b"] = Evidence(other, run=7301)
        out["same run"] = Evidence(other)
        return out

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.stored = {}
        for name in ("pass", "undeclared", "waived", "flip", "rerun", "not first", "no run"):
            cls.stored[name] = cls.shop.pool.submit(cls.keep, name)

    @classmethod
    def keep(cls, name):
        cls.running[name].result()
        database = cls.shop.database()
        return cls.evidence[name].store(database), database

    def saved(self, name, verdict):
        """The answer and the rows of one stored verdict."""
        answer, database = self.stored[name].result()
        self.assertEqual((answer.exit, answer.verdict), (0, verdict), str(answer))
        self.assertIs(answer.json["stored"], True, str(answer))
        found = rows(database, "SELECT * FROM ab_verdicts")
        self.assertEqual([one["verdict"] for one in found], [verdict])
        items = {one["path"]: one["result"] for one in rows(database, "SELECT * FROM ab_items")}
        runs = {one["id"]: one for one in rows(database, "SELECT * FROM ab_runs")}
        return found[0], items, runs, database

    def test_a_good_verdict_is_stored_with_the_items_of_both_arms(self):
        """Red: the record of an admission does not say what changed."""
        verdict, items, runs, _ = self.saved("pass", PASS)
        self.assertEqual({k: v for k, v in items.items() if v != "same"},
                         {LABEL: "changed", LABEL + "::Label.test_print": "changed",
                          TRAY: "added", CARRY: "added"})
        for item in (BASKET, ADD, PICTURE, R1, R3):
            self.assertEqual(items.get(item), "same", item)
        self.assertEqual(verdict["planted_checked"], 1)
        self.assertEqual((runs[verdict["a_run"]]["arm"], runs[verdict["a_repeat_run"]]["arm"]),
                         ("A", "A"))
        self.assertNotEqual(verdict["a_run"], verdict["a_repeat_run"])
        self.assertEqual(verdict["b_run"], "7001#1")

    def test_every_attempt_of_every_counted_workflow_is_stored(self):
        """Red: the failed attempt is missing from the record of the flip."""
        _, _, runs, _ = self.saved("flip", FAIL)
        self.assertEqual({k: v["status"] for k, v in runs.items() if v["arm"] == "B"},
                         {"7001#1": "failed", "7001#2": "complete", "8001#1": "complete"})
        self.assertEqual(sum(one["arm"] == "A" for one in runs.values()), 2)

    def test_the_reason_of_a_bad_verdict_can_be_read_back(self):
        """Red: the ledger says FAIL and nobody can find out why."""
        for name, verdict in (("flip", FAIL), ("undeclared", FAIL)):
            with self.subTest(name):
                _, items, _, _ = self.saved(name, verdict)
                self.assertEqual(items.get("reason:" + self.out(name).reason), "not_measured")

    def test_a_green_attempt_after_a_lost_one_is_the_b_run(self):
        """Red: a good sprint cannot be stored because its first runner was lost."""
        verdict, _, runs, _ = self.saved("rerun", NO_CHANGE)
        self.assertEqual(verdict["b_run"], "7001#2")
        self.assertEqual(runs["7001#1"]["status"], "incomplete")

    def test_a_verdict_without_a_matching_run_is_stored_too(self):
        """Red: only convenient attempts leave a trace."""
        self.saved("not first", NOT_MEASURED)
        self.saved("no run", INCOMPLETE)

    def test_waivers_are_stored_with_their_source(self):
        """Red: an exception was made and nobody knows by whom."""
        _, _, _, database = self.saved("waived", PASS)
        found = {one["item"]: one["owner_source_id"]
                 for one in rows(database, "SELECT * FROM waivers")}
        self.assertEqual(found, {TRAY: "github:comment:4711", CARRY: "github:comment:4711"})

    def test_the_same_verdict_twice_is_one(self):
        """Red: a repeated command doubles the record, or fails."""
        _, _, _, database = self.saved("pass", PASS)
        before = sizes(database)
        again = self.evidence["pass"].store(database)
        self.assertEqual(again.exit, 0, str(again))
        self.assertIs(again.json["stored"], False)
        self.assertEqual(sizes(database), before)

    def test_a_used_verdict_id_with_another_b_is_refused(self):
        """Red: a new result disappears behind an old one of the same name."""
        self.saved("pass", PASS)
        self.verdict(self.out("other b"), PASS)
        database = self.copy("pass")
        before = sizes(database)
        out = self.evidence["other b"].store(database)
        self.assertEqual((out.exit, out.reason), (2, "verdict_differs"), str(out))
        self.assertEqual(sizes(database), before)

    def test_a_used_run_id_with_another_tree_is_refused(self):
        """Red: one run id stands for two different runs."""
        self.saved("pass", PASS)
        self.verdict(self.out("same run"), PASS)
        database = self.copy("pass")
        before = sizes(database)
        out = self.evidence["same run"].store(database, "V-2")
        self.assertEqual((out.exit, out.reason), (2, "run_differs"), str(out))
        self.assertEqual(sizes(database), before)

    def copy(self, name):
        """The database of a stored verdict, for a test that writes more into it."""
        return shutil.copy(self.stored[name].result()[1], self.shop.folder("db") / "control.db")

    def test_a_ledger_refusal_is_the_answer_and_leaves_nothing(self):
        """Red: a refused verdict looks like a FAIL, or leaves half a record."""
        self.out("locked")
        database = self.shop.database()
        holder = sqlite3.connect(database, isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            out = self.evidence["locked"].store(database)
        finally:
            holder.close()
        self.assertEqual((out.exit, out.reason), (2, "lock_held"), str(out))
        self.assertEqual(sizes(database)["ab_runs"], 0)

    def test_a_missing_store_is_a_refusal_not_a_crash(self):
        """Red: a typing error in the path reads like a failed sprint."""
        self.out("locked")
        path = self.shop.folder("db") / "absent.db"
        out = self.evidence["locked"].store(path)
        self.assertEqual((out.exit, out.reason), (2, "store_missing"), str(out))
        self.assertFalse(path.exists())

    def test_a_late_ledger_refusal_takes_back_what_was_written_before_it(self):
        """Red: a FAIL is forgotten by a new run on the same tree, or half a record stays."""
        self.saved("flip", FAIL)
        self.verdict(self.out("after the flip"), NO_CHANGE)
        database = self.copy("flip")
        before = sizes(database)
        out = self.evidence["after the flip"].store(database, "V-2")
        self.assertTrue(out.refused, str(out))
        self.assertEqual(sizes(database), before)

    def test_two_writers_at_once_store_one_verdict(self):
        """Red: two sessions finish the same sprint and the record is there twice or torn."""
        self.out("locked")
        database = self.shop.database()
        both = [self.shop.pool.submit(self.evidence["locked"].store, database) for _ in range(2)]
        answers = [one.result() for one in both]
        stored = [one for one in answers if (one.json or {}).get("stored") is True]
        self.assertEqual(len(stored), 1, [str(one) for one in answers])
        for one in answers:
            if one is not stored[0]:
                self.assertTrue(one.exit == 0 and one.json["stored"] is False
                                or (one.exit, one.reason) == (2, "lock_held"), str(one))
        self.assertEqual((sizes(database)["ab_verdicts"], sizes(database)["ab_runs"]), (1, 4))


class WaivedOutput(unittest.TestCase):
    """76: an output the owner accepts by its own name can be stored.

    The brief names the output's judgement, the waiver names the same item, and
    the store writes what the compare answered. A file that is missing is the
    missing item and its waiver; one that is there and says FAIL is named on
    its own as `output:<path>` and is not covered by the missing one.
    """

    @classmethod
    def setUpClass(cls):
        cls.shop = lib.shop()
        cls.database = cls.shop.database()

    def scene(self, bad=None):
        line = self.shop.line()
        line.pr(11, dict(NEW_TRAY), [row(TRAY, "added")])
        self.shop.flush()
        evidence = Evidence(line)
        evidence.output(R3, None, arms="arb")     # missing in every arm
        evidence.waive(R3, source="github:comment:4711")
        if bad is not None:
            evidence.output(R1, bad, arms="arb")
        return evidence

    def test_a_missing_output_waived_by_its_own_name_is_stored(self):
        evidence = self.scene()
        out = evidence.go()
        self.assertEqual(out.verdict, PASS, str(out))
        stored = evidence.store(self.database)
        self.assertEqual(stored.exit, 0, stored.stdout + stored.stderr)
        self.assertTrue(stored.json["stored"], str(stored.json))

    def test_an_unusable_output_without_its_own_waiver_is_not_a_pass(self):
        evidence = self.scene(lib._output("R1", verdict="FAIL"))
        out = evidence.go()
        self.assertEqual(out.verdict, NOT_MEASURED, str(out))
        self.assertIn("output:" + R1, json.dumps(out.json))

    # 78: every copy that exists in an arm is judged by itself, whatever the
    # path's own item says and however the arms differ

    def test_a_candidate_copy_that_is_unusable_is_named_on_its_own(self):
        """Red: B's half-written file is only `changed`, and a declared or
        waived change lets an unusable output through."""
        evidence = self.scene()
        evidence.output(R1, lib._output("R1", verdict="FAIL"), arms="b")
        evidence.waive(R1, source="github:comment:4712")
        out = evidence.go()
        self.assertEqual(out.verdict, NOT_MEASURED, str(out))
        self.assertIn("output:" + R1, json.dumps(out.json))

    def test_a_new_output_that_is_unusable_is_named_on_its_own(self):
        """Red: a file new in B and half-written is only `added`, and its
        waiver lets it through."""
        evidence = self.scene()
        evidence.output(R1, None, arms="ar")
        evidence.output(R1, lib._output("R1", verdict="FAIL"), arms="b")
        evidence.waive(R1, source="github:comment:4713")
        out = evidence.go()
        self.assertEqual(out.verdict, NOT_MEASURED, str(out))
        self.assertIn("output:" + R1, json.dumps(out.json))

    def test_a_listed_file_that_cannot_be_read_is_named_on_its_own(self):
        """Red: a path the manifest lists and the folder no longer yields is
        skipped without a word (the OS failure is the only part mocked)."""
        import os
        import pathlib
        import sys
        from unittest import mock
        sys.path.insert(0, os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        import sprint_ab

        class Unreadable(pathlib.Path):
            _flavour = type(pathlib.Path())._flavour

            def read_bytes(self):
                if self.name == "r1.json":
                    raise OSError("gone")
                return pathlib.Path.read_bytes(self)

        evidence = self.scene()
        record = sprint_ab.collect(evidence.write())
        with mock.patch.object(sprint_ab, "Path", Unreadable):
            result = sprint_ab.compare(record)
        self.assertEqual(result.verdict, NOT_MEASURED, str(result.items))
        self.assertIn("output:" + R1, json.dumps(result.items))


if __name__ == "__main__":
    unittest.main()
