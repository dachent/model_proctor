#!/usr/bin/env python3
"""Second acceptance file of the sprint A/B compare: the rules G1 to G7.

It looks only at exit codes, JSON and rows of a real control.db. README.md in the
review folder says what is binding. Every class also stores each of its verdicts
and reads it back (rule G6, `Stored`).
"""
import functools
import json
import unittest
import ab_acceptance2_lib as lib
from ab_acceptance2_lib import (BUOY, CHART, LOG, MANIFEST, PINNED, PLOT, QUAY, ROPE, SOURCE,
                                VERIFY, Line, Scene, manifest, results, rows, run, sizes, source)
PASS, FAIL, NO_CHANGE = "PASS", "FAIL", "NO OUTPUT CHANGE"
NOT_MEASURED, INCOMPLETE, REFUSED = "NOT_MEASURED", "INCOMPLETE", "REFUSED"
EXITS = {FAIL: 1, NOT_MEASURED: 3, INCOMPLETE: 3}
MUST_KEEP = ("not_measured", "noise_floor")
STATUS = {"green": ("complete",), "red": ("failed",), "red-cancelled": ("failed",),
          "lost": ("incomplete",), "running": ("running", "incomplete")}
BEACON = "lib/harbor/tests/test_beacon.py"
PIER = "lib/harbor/tests/test_pier.py"
HULL = "lib/harbor/tests/test_hull.py"
SAIL = "sail/tests/test_sail.py"
FLAG = "extras/tests/test_flag.py"
ODD = "lib/harbor/tests/data/a=b.txt"
RING, LIGHT = BUOY + "::Buoy.test_ring", BUOY + "::Buoy.test_light"
MOVED_LIGHT, HOIST = BEACON + "::Buoy.test_light", SAIL + "::Sail.test_hoist"
CALM = {SOURCE: b"LEVEL = 4\n"}
BUOY2 = {BUOY: source("Buoy", "test_ring", "test_light", note="2")}

@functools.lru_cache(None)
def repo():
    return lib.Repo()

def tearDownModule():
    repo().close()

def row(name, kind):
    return {"test": name, "kind": kind}

def renamed(old, new):
    return {"from": old, "to": new, "kind": "renamed"}

def sprint(changes, *declared, **manifest_changes):
    """One pull request with its declaration."""
    return Scene(Line(repo(), **manifest_changes).pr(21, changes, list(declared)))

def moved(*declared, **more):
    """BUOY moves to BEACON with the same bytes, unless `text` says otherwise."""
    return sprint({BUOY: None, BEACON: more.get("text") or lib.base_files()[BUOY]},
                  renamed(BUOY, BEACON), *declared)

class Stored:
    """G6 for every scene of a class; and the helpers of the tests."""
    maxDiff = None
    scenes = None
    @classmethod
    def setUpClass(cls):
        if cls.scenes is None:      # all repositories at once; a class runs only its own
            for one in Stored.__subclasses__():
                one.scenes = one.build()
            repo().flush()
        cls.running = {name: repo().pool.submit(one.go) for name, one in cls.scenes.items()}
        case = cls("test_g6_every_verdict_of_this_class_is_stored_as_compare_said_it")
        cls.storing = {name: repo().pool.submit(case.kept, name) for name in cls.scenes}
    def out(self, name):
        return self.running[name].result()
    def verdict(self, name, verdict, reason=None):
        out = self.out(name)
        self.assertEqual((out.verdict, out.exit, out.reason),
                         (verdict, EXITS[verdict], reason or out.reason), str(out))
        return out
    def good(self, name, *verdicts, **items):
        out = self.out(name)
        self.assertIn(out.verdict, verdicts or (PASS,), str(out))
        self.assertEqual(out.exit, 0, str(out))
        for item, state in items.items():
            self.assertEqual(out.items.get(item), state, str(out))
        return out
    def undeclared(self, name, *items):
        out = self.verdict(name, FAIL, "undeclared_change")
        self.assertEqual(sorted(out.data["undeclared"]), sorted(items), str(out))
    def false_row(self, name, item):
        out = self.verdict(name, FAIL, "declared_change_missing")
        self.assertIn(item, out.data["missing_declared"], str(out))
    def no_verdict(self, name, *reasons, names=""):
        """Refused or NOT_MEASURED: the builder's choice, as in the first file."""
        out = self.out(name)
        self.assertIn((out.verdict, out.exit), ((REFUSED, 2), (NOT_MEASURED, 3)), str(out))
        self.assertIn(out.reason, reasons or (out.reason,), str(out))
        self.assertIn(names, out.text)
    def same_as_compare(self, scene, out, database, verdict_id="V-1"):
        """The rows under one verdict id are what compare said about this scene."""
        one, = [one for one in rows(database, "ab_verdicts") if one["id"] == verdict_id]
        self.assertEqual((one["verdict"], one["sprint"]), (out.verdict, scene.sprint))
        self.assertEqual(one["planted_checked"], int(out.data["planted_checked"]))
        self.assertEqual(sorted(json.loads(one["declared_changes"] or "[]")),
                         sorted(out.data["declared"]))
        items = {item["path"]: item["result"] for item in rows(database, "ab_items")
                 if item["verdict_id"] == verdict_id and item["result"] != "same"}
        want = dict(out.items)
        if out.exit:
            want["reason:%s" % out.reason] = "not_measured"
        self.assertEqual(items, want)
        self.assertEqual({item["item"]: item["owner_source_id"]
                          for item in rows(database, "waivers")
                          if item["verdict_id"] == verdict_id}, out.data["waived"])
        self.runs_of(scene, out, one, {item["id"]: item for item in rows(database, "ab_runs")})
    def runs_of(self, scene, out, verdict, stored):
        named = {arm: "%s#%s" % (one["run_id"], one["attempt"])
                 for arm, one in scene.arms.items()}
        counted = json.loads(scene.repo.trees[scene.base].get(
            MANIFEST, scene.repo.trees[scene.head].get(MANIFEST))[1])["workflows"]
        for one in scene.runs:
            if one["name"] not in counted or one["at"]:
                continue
            for number, state in enumerate(one["attempts"], 1):
                name = "%d#%d" % (one["id"], number)
                found = stored.get(name) or {}
                self.assertEqual((found.get("arm"), found.get("sprint")), ("B", scene.sprint), name)
                if state != "red" or name != named["candidate"]:    # its own red run: `complete`
                    self.assertIn(found["status"], STATUS[state], name)
        a_run = "%s:A=%s" % (scene.sprint, scene.alias) if scene.alias else named["reference"]
        self.assertEqual((verdict["a_run"], verdict["a_repeat_run"]), (a_run, named["repeat"]))
        self.assertEqual((stored[a_run]["arm"], stored[named["repeat"]]["arm"]), ("A", "A"))
        if out.verdict in (PASS, NO_CHANGE, FAIL):
            self.assertEqual(verdict["b_run"], named["candidate"])
    def then(self, first, second, same_id=True):
        """Store `first`, then `second` into the same store."""
        self.out(first), self.out(second)
        database = repo().database()
        self.assertEqual(self.scenes[first].store(database).exit, 0)
        before = sizes(database)
        return self.scenes[second].store(database, "V-1" if same_id else "V-2"), database, before
    def refused(self, answer, database, before, *codes):
        self.assertEqual((answer.exit, answer.verdict), (2, REFUSED), str(answer))
        self.assertIn(answer.reason, codes or (answer.reason,), str(answer))
        self.assertEqual(sizes(database), before, "a refused store left rows")
    def kept(self, name):
        """Store it, read it, store it again, store it with one difference."""
        scene, out = self.scenes[name], self.out(name)
        if scene.alias or out.verdict in (REFUSED, "CRASH"):
            return              # an alias needs a filled store: G7TheAlias
        database = repo().database()
        before, answer = sizes(database), scene.store(database)
        if answer.exit and out.verdict == NOT_MEASURED and out.reason not in MUST_KEEP:
            self.refused(answer, database, before)     # evidence nobody can use
            return
        self.assertEqual((answer.exit, answer.data.get("stored")), (0, True), str(answer))
        self.same_as_compare(scene, out, database)
        before, again = sizes(database), scene.store(database)
        self.assertEqual((again.exit, again.data.get("stored"), again.reason),
                         (0, False, "already"), str(again))
        self.assertEqual(sizes(database), before)
        self.refused(scene.store(database, "V-1", *scene.args, "--sprint", "another"),
                     database, before, "verdict_differs", "run_differs")
    def test_g6_every_verdict_of_this_class_is_stored_as_compare_said_it(self):
        """Without G6: the record of an admission says less, or something else, than the brief."""
        for name, job in self.storing.items():
            with self.subTest(name):
                job.result()

class G1CountsPerArm(Stored, unittest.TestCase):
    @classmethod
    def build(cls):
        sail = {SAIL: source("Sail", "test_hoist")}
        three = manifest(suites=["lib/harbor/tests", "tools/tests", "sail/tests"])
        first, flag = {**sail, MANIFEST: three}, {FLAG: source("Flag", "test_raise")}
        out = {
            "first sprint": Scene(Line(repo(), brought=True).pr(21, first, [row(SAIL, "added")])),
            "new suite": sprint(first, row(SAIL, "added")),
            "new suite, manifest silent": sprint(sail, row(SAIL, "added")),
            "new suite not run": sprint(first, row(SAIL, "added")).set(HOIST, None),
            "suite dropped": sprint({ROPE: None}, row(ROPE, "dropped")),
            "suite dropped in silence": sprint({ROPE: None}),
            "suite moved": sprint({ROPE: None, SAIL: lib.base_files()[ROPE], MANIFEST: manifest(
                suites=["lib/harbor/tests", "sail/tests"])}, renamed(ROPE, SAIL)),
            "result left out": sprint(BUOY2, row(BUOY, "changed"), row(LIGHT, "dropped"))
            .set(LIGHT, None),
        }
        out["file outside every list"] = Scene(Line(repo()).pr(
            21, flag, [row(FLAG, "added")], hide=("extras/tests",))).set(
                FLAG + "::Flag.test_raise", None)
        return out
    def test_the_sprint_that_brings_the_manifest_and_a_suite_can_pass(self):
        """Without G1: sprint 1 (8 suites on main, 9 at the head) never gets a verdict."""
        self.good("first sprint", **{SAIL: "added", HOIST: "added"})
    def test_a_new_suite_that_ran_is_good(self):
        """Without G1: a suite can only be added by a sprint that is never judged."""
        self.good("new suite", **{HOIST: "added"})
    def test_a_new_suite_that_the_manifest_does_not_name_gives_no_verdict(self):
        """Without it: the next sprint is refused for a gap that this one made."""
        self.no_verdict("new suite, manifest silent", "manifest_incomplete", names="sail/tests")
    def test_a_new_suite_that_did_not_run_gives_no_verdict(self):
        """Without G1: the sprint adds a suite that nobody ever ran, and passes."""
        self.no_verdict("new suite not run", "results_short", names=SAIL)
    def test_a_test_file_that_no_list_knows_needs_its_result(self):
        """Without G1: a file outside manifest and baseline is added and never runs."""
        self.no_verdict("file outside every list", "results_short", names=FLAG)
    def test_a_dropped_suite_that_is_declared_is_good(self):
        """Without G1: a suite can never be retired."""
        self.good("suite dropped", **{ROPE: "changed"})
    def test_a_suite_dropped_in_silence_is_a_fail(self):
        """Without G1's last sentence: `expected 0` hides a lost suite."""
        self.undeclared("suite dropped in silence", ROPE, ROPE + "::Rope.test_knot")
    def test_a_suite_in_a_new_folder_is_good(self):
        """Without G1: a test folder can never be renamed."""
        self.good("suite moved", **{ROPE: "changed", SAIL: "changed"})
    def test_a_result_left_out_is_not_a_dropped_test(self):
        """Without the count of B (mutant m10): `dropped` hides a test that still exists."""
        self.no_verdict("result left out", "results_short")

class G2ModeAndId(Stored, unittest.TestCase):
    @classmethod
    def build(cls):
        program = {BUOY: ("100755", lib.base_files()[BUOY])}
        return {"chmod": sprint(program), "chmod declared": sprint(program, row(BUOY, "changed"))}
    def test_a_chmod_in_silence_is_an_undeclared_change(self):
        """Without G2: the pinned check lists the file, the tool does not, nobody can fix it."""
        self.undeclared("chmod", BUOY)
    def test_a_declared_chmod_is_good(self):
        """Without G2: an honest chmod of a test file blocks the sprint for good."""
        self.good("chmod declared", **{BUOY: "changed"})

class G3Declarations(Stored, unittest.TestCase):
    @classmethod
    def build(cls):
        buoy, skip = lib.base_files()[BUOY], source("Buoy", "test_ring", "test_dim!skipped")
        to_skip = (row(BUOY, "changed"), renamed(LIGHT, BUOY + "::Buoy.test_dim"))
        beacon = BEACON + "::Buoy.test_light"
        out = {
            "never added": sprint(BUOY2, row(BUOY, "changed"),
                                  row(BUOY + "::Buoy.test_horn", "added")),
            "still there": sprint(BUOY2, row(BUOY, "changed"), row(RING, "dropped")),
            "still runs": sprint(BUOY2, row(BUOY, "changed"), row(RING, "newly_skipped")),
            "changed and dropped": sprint(BUOY2, row(BUOY, "changed"), row(BUOY, "dropped")),
            "move": moved(),
            "move, new skip": moved().set(beacon, "skipped"),
            "move, skip declared": moved(row(beacon, "newly_skipped")).set(beacon, "skipped"),
            "move, edited": moved(text=buoy + b"# weaker\n"),
            "move, edit declared": moved(row(BEACON, "changed"), text=buoy + b"# better\n"),
            "name of a skip": sprint({BUOY: skip}, *to_skip),
            "name of a skip, declared": sprint({BUOY: skip}, *to_skip, row(
                BUOY + "::Buoy.test_dim", "newly_skipped")),
            "one into two": sprint({BUOY: None, BEACON: buoy, PIER: buoy},
                                   renamed(BUOY, BEACON), renamed(BUOY, PIER)),
        }
        two = Line(repo(), files={PIER: buoy + b"# twin\n"})
        out["two into one"] = Scene(two.pr(21, {BUOY: None, PIER: None, BEACON: buoy}, [
            renamed(BUOY, BEACON), renamed(PIER, BEACON)]))
        out["two steps, one file"] = Scene(Line(repo()).pr(21, BUOY2, [row(BUOY, "changed")]).pr(
            22, {BUOY: buoy + b"# 3\n"}, [row(BUOY, "changed")]))
        out["added, then changed"] = Scene(Line(repo()).pr(
            21, {PIER: source("Pier", "test_deck")}, [row(PIER, "added")]).pr(
            22, {PIER: source("Pier", "test_deck", note="2")}, [row(PIER, "changed")]))
        out["added, then dropped"] = Scene(Line(repo()).pr(
            21, {PIER: source("Pier", "test_deck")}, [row(PIER, "added")]).pr(
            22, {PIER: None}, [row(PIER, "dropped")]))
        old = {lib.DECLARED % 21: b"[]"}
        deep = {CHART: b"spot,depth\nnorth,5\n"}
        rewritten = {lib.DECLARED % 21: json.dumps([row(CHART, "changed")]).encode()}
        out["old file, late row"] = Scene(Line(repo(), files=old).pr(21, deep).pr(22, rewritten))
        out["old file, in time"] = Scene(Line(repo(), files=old).pr(
            21, deep, [row(CHART, "changed")]))
        out["written by declare"] = cls.by_declare()
        # AB-1#16's own case: a test file of A keeps its path, its test names and
        # its passes, and its **body** changes -- the one shape a chmod does not
        # reach ("weakened" is a changed test file, R14).
        weaker = lib.base_files()[BUOY] + b"# weaker\n"
        out["changed body"] = sprint({BUOY: weaker})
        out["changed body, declared"] = sprint({BUOY: weaker}, row(BUOY, "changed"))
        return out
    @classmethod
    def by_declare(cls):
        """A mixin gets a test: it runs under the class that inherits it."""
        text = ("import unittest\nclass Shared(object):\n    def test_dry(self): pass\n%s"
                "class Hull(Shared, unittest.TestCase):\n    def test_paint(self): pass\n")
        line = Line(repo(), files={HULL: (text % "").encode()})
        change = {HULL: (text % "    def test_float(self): pass\n").encode()}
        step = line.step(21, change)
        repo().flush()
        shas, new = repo().shas, HULL + "::Hull.test_float"
        said = repo().tool("declare", "--repo", repo().path, "--base", shas[line.base],
                           "--head", shas[step], "--pr", 21)
        found = json.loads(said[1])["rows"]
        assert new in results(repo().trees[step]), "the scene is wrong"
        if row(new, "added") not in found:      # what git alone cannot see, added by hand
            found.append(row(new, "added"))
        return Scene(line.pr(21, change, found))
    def test_an_addition_that_is_not_there(self):
        """Without G3: a promised test is missing and the edited file hides it."""
        self.false_row("never added", BUOY + "::Buoy.test_horn")
    def test_a_removal_that_did_not_happen(self):
        """Without G3: the brief says that a test is gone while it still runs."""
        self.false_row("still there", RING)
    def test_a_skip_that_did_not_happen(self):
        """Without G3: a standing excuse for a skip that comes later."""
        self.false_row("still runs", RING)
    def test_two_kinds_for_one_file_are_not_both_true(self):
        """Without G3: the false one of two rows is covered by the true one."""
        self.false_row("changed and dropped", BUOY)
    def test_a_move_is_good(self):
        """Without this case: the rule forbids every move."""
        self.good("move", **{BUOY: "changed", BEACON: "changed", MOVED_LIGHT: "changed"})
    def test_a_move_does_not_cover_a_new_skip(self):
        """Without G3: a test is switched off by moving its file."""
        self.undeclared("move, new skip", MOVED_LIGHT)
        self.good("move, skip declared", **{MOVED_LIGHT: "changed"})
    def test_a_move_does_not_cover_an_edit(self):
        """Without G3: a test is weakened by moving its file."""
        self.undeclared("move, edited", BEACON)
        self.good("move, edit declared", **{BEACON: "changed"})
    def test_a_new_name_does_not_cover_a_new_skip(self):
        """Without G3: a test is switched off by renaming it."""
        self.undeclared("name of a skip", BUOY + "::Buoy.test_dim")
        self.good("name of a skip, declared", **{BUOY + "::Buoy.test_dim": "changed"})
    def test_both_sides_of_a_move_are_unique(self):
        """Without G3: two files become one, and two tests are lost under a harmless word."""
        for name, item in (("two into one", BEACON), ("one into two", BUOY)):
            with self.subTest(name):
                out = self.out(name)
                self.assertIn(out.verdict, (FAIL, REFUSED), str(out))
                self.assertIn(item, out.text)
    def test_two_steps_may_change_one_file(self):
        """Without this case: `used once` fails every sprint in which two steps edit a file."""
        self.good("two steps, one file", **{BUOY: "changed"})
    def test_a_later_step_may_change_what_an_earlier_one_added(self):
        """Without this case: a merged, true declaration turns false and cannot be repaired."""
        self.good("added, then changed", **{PIER: "added"})
    def test_a_later_step_may_drop_what_an_earlier_one_added(self):
        """Without this case: the same; both rows were true and nothing is left to see."""
        self.good("added, then dropped", PASS, NO_CHANGE)
    def test_a_row_written_after_the_merge_is_late_in_an_old_file_too(self):
        """Without G3: a file that exists at the base can be rewritten when B is red."""
        self.assertEqual(self.verdict("old file, late row", NOT_MEASURED).items.get(CHART),
                         "not_measured")
        self.good("old file, in time", **{CHART: "changed"})
    def test_what_declare_writes_is_true(self):
        """Without G3: `declare` names tests of a mixin that never run under that name."""
        self.good("written by declare", **{HULL + "::Hull.test_float": "added"})
    def test_a_changed_body_with_no_declaration_is_an_undeclared_change(self):
        """AB-1#16: a test file of A keeps its path, its names and its passes and
        its body changes -- "weakened" is a changed test file (R14) -- and with no
        declaration it is a FAIL naming that path, through the shipped compare."""
        self.undeclared("changed body", BUOY)
        record = json.loads(
            self.scenes["changed body"].record.read_text(encoding="utf-8"))
        runs = record["facts"]["runs"]
        theirs = (runs.get("reference") or {}).get("tests") or {}
        ours = (runs.get("candidate") or {}).get("tests") or {}
        self.assertEqual(sorted(theirs), sorted(ours),
                         "the scene changed the names, not only the body")
        self.assertEqual(sorted(set(ours.values())), ["pass", "skipped"],
                         "the scene changed a pass, not only the body")
    def test_a_changed_body_with_its_declaration_passes_and_the_brief_lists_it(self):
        """AB-1#16: the same change, declared, is a PASS, and the compare's own
        brief lists the file by name under Declarations."""
        out = self.good("changed body, declared", **{BUOY: "changed"})
        self.assertIn("## Declarations", out.stdout, out.stdout[-900:])
        self.assertIn("- preregistered `%s` changed" % BUOY, out.stdout,
                      "the brief does not name the declared change")

class G4WhoRanWhat(Stored, unittest.TestCase):
    @classmethod
    def build(cls):
        calm = Line(repo()).pr(21, CALM)
        alone = Line(repo(), workflows=[VERIFY], test_steps={VERIFY: lib.STEPS[VERIFY]}).pr(
            21, CALM)
        pinned = run(9002, PINNED, "green")
        def ran(*runs, pin=pinned, line=calm):
            return Scene(line).host(*runs, *([dict(pin)] if pin else []))
        def twice(first, jobs="one"):
            return ran(run(9001, VERIFY, first, "green", jobs=jobs)).b(9001, 2)
        green = run(9001, VERIFY, "green")
        first, second = run(9005, VERIFY, "green", start=6), run(9001, VERIFY, "green", start=8)
        out = {
            "unknown run": Scene(calm).b(4000),
            "uncounted run": ran(green, run(9009, "Docs", "green")).b(9009),
            "run of the base": ran(green, run(9000, VERIFY, "green", at=calm.base)).b(9000),
            "attempts of one run": Scene(calm), "A is B": Scene(calm, a=9001),
            "repeat is B": Scene(calm, a=9000), "B of another commit": Scene(calm),
            "saved copy": twice("red").edit("9001-1", run_attempt=2, status="completed",
                                            conclusion="success"),
            "other commit": Scene(calm).edit("9001-1", head_sha="d" * 40),
            "other id": Scene(calm).edit("9001-1", id=9077),
            "other workflow": twice("red").edit("9001-1", name="Docs"),
            "newest differs": ran(run(9001, VERIFY, "red")).edit("9001-1", conclusion="success"),
            "second job": ran(run(9001, VERIFY, "green", jobs="second")),
            "red second job": twice("red", "second"), "red after green job": twice("red", "both"),
            "red, then cancelled": twice("red-cancelled", "second"),
            "lost, then green": twice("lost", "second"),
            "earlier run, higher id": ran(second, first).b(9005),
            "later run, lower id": ran(second, first).b(9001),
            "summary of Verify": Scene(calm),
            "summary lies": ran(green, pin=run(9002, PINNED, "red"), line=alone),
            "summary is red": ran(green, pin=run(9002, PINNED, "red"), line=alone),
            "summary is green": ran(green, line=alone),
            "summary of the lost attempt": ran(green, pin=run(9002, PINNED, "lost", "green")),
            "summary of the last attempt": ran(green, pin=run(9002, PINNED, "lost", "green")),
        }
        out["attempts of one run"].arms["repeat"].update(run_id="71", attempt=2)
        out["B of another commit"].arms["candidate"]["sha"] = calm.base
        out["summary of Verify"].pinned["run_id"] = 9001
        out["summary is red"].pinned["conclusion"] = "failure"
        out["summary of the last attempt"].pinned["run_attempt"] = 2
        frozen = Line(repo())
        frozen.base = frozen.push({}).head      # main's merge: another commit, the same tree
        out["A on the frozen head"] = Scene(frozen.pr(21, CALM))
        out["A on the frozen head"].arms["reference"]["sha"] = repo().parents[frozen.base][0]
        out["A on the frozen head"].fresh = True
        return out
    def test_b_is_a_counted_run_of_the_host_on_the_frozen_head(self):
        """Without G4: any local result file is B, and the host's run proves nothing."""
        for name in ("unknown run", "uncounted run", "run of the base", "B of another commit"):
            with self.subTest(name):
                self.no_verdict(name)
    def test_the_three_arms_are_three_attempts(self):
        """Without G4: one run is compared with itself and shows no change."""
        for name in ("A is B", "repeat is B"):
            with self.subTest(name):
                self.no_verdict(name)
        self.good("attempts of one run", NO_CHANGE)
    def test_a_may_have_run_on_the_previous_frozen_head(self):
        """Without this case: the sha rule for B is applied to A and stops every next sprint."""
        self.good("A on the frozen head", NO_CHANGE)
    def test_a_saved_attempt_is_the_one_its_name_says(self):
        """Without G4: the green attempt is saved over the red one and the flip is gone."""
        for name in ("saved copy", "other commit", "other id", "other workflow"):
            with self.subTest(name):
                self.no_verdict(name, names="9001")
    def test_the_newest_attempt_agrees_with_the_list(self):
        """Without G4: the host's list says failure and the tool believes the other file."""
        self.no_verdict("newest differs", names="9001")
    def test_the_test_step_may_be_in_any_job(self):
        """Without G4: a workflow with a lint job in front is `runner_lost` for ever."""
        self.good("second job", NO_CHANGE)
        self.good("lost, then green", NO_CHANGE)
    def test_a_red_test_step_in_any_job_is_red(self):
        """Without G4: red tests count as a lost runner and the repetition passes."""
        for name in ("red second job", "red after green job", "red, then cancelled"):
            with self.subTest(name):
                self.verdict(name, FAIL, "same_tree_flip")
    def test_the_first_run_is_the_first_by_the_clock(self):
        """Without the clock (mutant m2): the lower id wins and the author picks the run."""
        self.good("earlier run, higher id", NO_CHANGE)
        self.no_verdict("later run, lower id", "candidate_not_first")
    def test_the_summary_is_the_pinned_checks_own(self):
        """Without G4 (mutant m3 too): the text of another run or attempt is believed."""
        self.no_verdict("summary of Verify", "pinned_summary_foreign", "pinned_summary_invalid")
        self.no_verdict("summary of the lost attempt", "pinned_summary_foreign",
                        "pinned_summary_invalid")
        self.good("summary of the last attempt", NO_CHANGE)
    def test_the_summarys_conclusion_is_the_hosts(self):
        """Without G4 (mutant m4 too): a red pinned check is written down as green."""
        out = self.out("summary lies")
        self.assertIn(out.verdict, (REFUSED, NOT_MEASURED, FAIL), str(out))
        self.verdict("summary is red", FAIL, "pinned_failed")
        self.good("summary is green", NO_CHANGE)

class G5TheRange(Stored, unittest.TestCase):
    @classmethod
    def build(cls):
        fix = {"tools/rope.py": b"LENGTH = 10  # hotfix\n"}
        out = {}
        for name in ("moved, not contained", "moved, contained"):
            line = Line(repo())
            start = line.base
            line.pr(21, CALM)
            hot = repo().commit({**line.tree(start), **fix}, start)
            if name == "moved, contained":
                line.pr(22, {}, head=repo().commit({**line.tree(), **fix}, line.head, hot))
            line.base = hot
            out[name] = Scene(line)
            out[name].pin_base = start if name == "moved, not contained" else hot
        out["admission open"] = Scene(Line(repo()).pr(21, CALM).admission())
        out["push, admission open"] = Scene(Line(repo()).pr(21, CALM).push(
            {SOURCE: b"LEVEL = 0\n"}).admission())
        line = Line(repo()).pr(21, CALM)
        out["home-made merge"] = Scene(line.push({SOURCE: b"LEVEL = 0\n"}, line.prs[0]["head"]))
        return out
    def test_a_base_that_the_head_does_not_contain(self):
        """Without G5: main has a hotfix, B ran without it, and the tool sees no change."""
        self.verdict("moved, not contained", NOT_MEASURED, "base_not_contained")
    def test_a_base_that_moved_and_was_merged_in_is_good(self):
        """Without this case: after a hotfix on main no sprint is admitted again."""
        self.good("moved, contained", NO_CHANGE)
    def test_an_open_admission_pull_request_is_ordinary(self):
        """Without this case: the rule refuses the state every admission is in."""
        self.good("admission open", NO_CHANGE)
    def test_an_open_pull_request_attributes_nothing(self):
        """Without G5: the admission PR contains every push, so no push is ever noticed."""
        self.no_verdict("push, admission open", "unattributed_commit",
                        names=repo().shas[self.scenes["push, admission open"].head][:7])
    def test_a_home_made_merge_is_not_a_pull_request(self):
        """Without the check of merges (mutant m11): an edit inside a merge has no author."""
        self.no_verdict("home-made merge", "unattributed_commit",
                        names=repo().shas[self.scenes["home-made merge"].head][:7])

class G6Store(Stored, unittest.TestCase):
    @classmethod
    def build(cls):
        calm = Line(repo()).pr(21, CALM)
        edited = Line(repo()).pr(21, BUOY2)
        both = ("reference", "repeat", "candidate")
        verify = run(9001, VERIFY, "green")
        out = {
            "new output": sprint(CALM, row(LOG, "added")).output(LOG, None, *both[:2]),
            "missing": Scene(calm).output(LOG, None, *both),
            "missing, waived": Scene(calm).output(LOG, None, *both).waive(LOG),
            "no outputs": Scene(Line(repo(), outputs=[]).pr(21, CALM)),
            "running": Scene(calm).host(verify, run(9002, PINNED, "running")),
            "finished": Scene(calm), "undeclared": Scene(edited),
            "waived": Scene(edited).waive(BUOY),
            "waived elsewhere": Scene(edited).waive(BUOY, source="jira:comment:8"),
            "red test": Scene(calm).set(RING, "fail"), "other red test": Scene(calm).set(
                LIGHT, "error"),
            "red run": Scene(calm).set(RING, "fail").host(run(9001, VERIFY, "red"),
                                                          run(9002, PINNED, "green")),
            "noisy, waived": Scene(calm).output(LOG, b"wind\n", "repeat").waive(LOG),
            "flip beside a waiver": Scene(edited).waive(BUOY).host(
                run(9001, VERIFY, "red", "green"), run(9002, PINNED, "green")).b(9001, 2),
            "waived by argument": sprint({ODD: b"1\n"}),
        }
        out["running"].pinned["conclusion"] = None
        out["waived by argument"].args = ("--waiver", ODD + "=github:comment:31")
        out["waived"].fresh = True
        return out
    def test_a_new_output_that_is_declared(self):
        """Without G6: PASS, but the ledger refuses it, because one path was not planted."""
        self.assertIs(self.good("new output", **{LOG: "added"}).data["planted_checked"], True)
    def test_a_missing_output(self):
        """Without G6: the stored verdict does not say which output is missing, and the
        owner's waiver gives a PASS that cannot be stored (sprint 1 before S10)."""
        self.assertEqual(self.verdict("missing", NOT_MEASURED).items, {LOG: "missing"})
        self.good("missing, waived", PASS, NO_CHANGE, **{LOG: "missing"})
    def test_a_manifest_without_outputs_measures_nothing(self):
        """Without G6: NO OUTPUT CHANGE although nothing was planted."""
        self.verdict("no outputs", NOT_MEASURED)
    def test_a_running_attempt_may_finish(self):
        """Without G6: who stores INCOMPLETE too early can never store the verdict."""
        self.verdict("running", INCOMPLETE, "run_not_finished")
        self.good("finished", NO_CHANGE)
        answer, database, _ = self.then("running", "finished", same_id=False)
        self.assertEqual((answer.exit, answer.data.get("stored")), (0, True), str(answer))
        self.same_as_compare(self.scenes["finished"], self.out("finished"), database, "V-2")
    def test_a_finished_attempt_never_goes_back(self):
        """Without G6 (mutant m8): a complete run becomes an incomplete one unseen."""
        answer, database, before = self.then("finished", "running", same_id=False)
        self.refused(answer, database, before, "run_differs")
    def test_one_verdict_id_holds_one_content(self):
        """Without G6 (mutant m12 too): `already`, while the store says something else."""
        self.verdict("undeclared", FAIL, "undeclared_change")
        self.good("waived"), self.good("waived elsewhere")
        self.verdict("red test", FAIL), self.verdict("other red test", FAIL)
        for pair in (("undeclared", "waived"), ("waived", "waived elsewhere"),
                     ("red test", "other red test")):
            with self.subTest(pair):
                self.refused(*self.then(*pair), "verdict_differs")
    def test_a_finished_red_run_is_a_fail(self):
        """Without G6: a sprint whose only run is red cannot be stored as FAIL."""
        self.verdict("red run", FAIL)
    def test_a_flip_beside_a_waiver(self):
        """Without G6: the waiver of the owner makes the FAIL of the flip impossible to store."""
        self.assertEqual(self.verdict("flip beside a waiver", FAIL, "same_tree_flip")
                         .data["waived"], {BUOY: "github:comment:31"})
    def test_a_waived_noisy_output(self):
        """Without this case: the owner's waiver does not help."""
        self.good("noisy, waived", PASS, NO_CHANGE, **{LOG: "not_measured"})
    def test_a_waiver_argument_ends_at_the_last_equals_sign(self):
        """Without it: a file with `=` in its name cannot be waived on the command line."""
        self.good("waived by argument", **{ODD: "added"})

class G7TheAlias(Stored, unittest.TestCase):
    """Sprint 1 is stored; its B is sprint 2's A."""
    @classmethod
    def build(cls):
        line = Line(repo()).pr(21, BUOY2, [row(BUOY, "changed")])
        first = Scene(line)
        after = Line(repo(), base=line.head)
        after.prs = list(line.prs)
        after.pr(22, {CHART: b"spot,depth\nsouth,2\n"}, [row(CHART, "changed")])
        out = {"first": first}
        for name, sprint_, alias in (("next", "tide-2", "9001#1"),
                                     ("alias of another run", "tide-2", "9002#1"),
                                     ("alias of a repetition", "tide-2", "9001#2"),
                                     ("own sprint", "tide-1", "9001#1")):
            one = out[name] = Scene(after, sprint_, first=9101, a=171)
            one.arms["reference"]["run_id"] = "9001"
            one.alias = alias
        out["other tree"] = Scene(Line(repo()).pr(21, CALM))     # also run 9001
        return out
    def test_an_honest_alias(self):
        """Without this case: from the second sprint on nothing can be admitted."""
        out = self.good("next", **{CHART: "changed"})
        answer, database, _ = self.then("first", "next", same_id=False)
        self.assertEqual((answer.exit, answer.data.get("stored")), (0, True), str(answer))
        self.same_as_compare(self.scenes["next"], out, database, "V-2")
    def test_an_alias_that_is_not_a(self):
        """Without G7: the record says that A was a run which nobody compared."""
        for name in ("alias of another run", "alias of a repetition"):
            with self.subTest(name):
                self.no_verdict(name)
                if self.out(name).verdict != REFUSED:
                    self.refused(*self.then("first", name, same_id=False))
    def test_an_alias_of_a_row_that_is_not_a(self):
        """Without G7: the same id with another tree, or a run of this very sprint, is A."""
        for first, name in (("other tree", "next"), ("first", "own sprint")):
            with self.subTest(name):
                self.refused(*self.then(first, name, same_id=False))
if __name__ == "__main__":
    unittest.main()
