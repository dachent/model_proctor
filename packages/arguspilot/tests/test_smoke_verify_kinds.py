#!/usr/bin/env python3
"""E2E-1/CTL-2: a bundle verifies only when every leg measured what it is for.

`verify` read a leg's `ran`/`skipped` only when the reading happened to carry
`ran`, and never looked inside a mission, a fault or the census at all -- so a
bundle whose eight legs all answered `reading={"stub": true}` verified GREEN
(neon finding 19). And `leg_counts` took the last line beginning with `OK`, so
a stray `OK` printed after `OK (skipped=2)` hid the skips (finding 20a).

Every case here is a bundle written to disk with a real manifest and digest, so
the verdict comes from the shipped `verify`, not from a helper that agrees with
itself. The census leg's reading is the module's own, taken from one real run of
that leg; the other kinds state exactly the keys their leg functions write, and
the full real run at the end of the report is the same shape end to end.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_smoke_verify_kinds.py" -v
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

for _path in (_HERE, PKG, REPO_ROOT / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import mission_runner  # noqa: E402
import smoke_run  # noqa: E402

CLOSED = smoke_run.expected_legs()
FAULT_CODE = {one[0]: one[2] for one in smoke_run.FAULTS}
FAULT_STATE = {one[0]: one[1] for one in smoke_run.FAULTS}


def kind_of(leg_id):
    """The fixture's own word for the leg's kind, from the unit's tables."""
    if leg_id in {"mission-%s" % one for one in smoke_run.EXPECTED_HOSTS}:
        return "mission"
    if leg_id in {"fault-%s" % one[0] for one in smoke_run.FAULTS}:
        return "fault"
    if leg_id == "outbound-scan":
        return "census"
    return "test"


def reading_for(kind, leg_id, census):
    """What a real leg of this kind records, as its own function writes it."""
    if kind == "mission":
        return {"host": leg_id.split("-", 1)[1],
                "states": {name: True for name in mission_runner.STATES},
                "red": []}
    if kind == "fault":
        fault = leg_id[len("fault-"):]
        return {"fault": fault, "state": FAULT_STATE[fault],
                "expected": FAULT_CODE[fault], "got": FAULT_CODE[fault],
                "red": True}
    if kind == "census":
        return json.loads(json.dumps(census, default=str))
    return {"file": "a_test.py", "what": "a leg", "ran": 7, "skipped": 0,
            "expected_failures": 0, "tail": ["OK"]}


class Bundle:
    """One bundle on disk, written the way `run` writes it."""

    def __init__(self, root, census):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.census = census

    def leg(self, leg_id, kind=None, reading=None, report=None):
        kind = kind or kind_of(leg_id)
        entry = {"id": leg_id, "kind": kind, "ok": True, "exit": 0,
                 "code": None, "seconds": 0.1,
                 "reading": (reading if reading is not None
                             else reading_for(kind, leg_id, self.census))}
        if report is not False:
            rel = report or ("legs/%s/census.json" % leg_id
                             if kind == "census" else
                             "legs/%s/report.json" % leg_id)
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"leg": leg_id}) + "\n",
                            encoding="utf-8")
            entry["report"] = rel
        return entry

    def whole(self, legs=None, artifacts=None, **changes):
        legs = legs if legs is not None else [self.leg(one) for one in CLOSED]
        data = {"schema": smoke_run.SCHEMA, "head": smoke_run.head_of(),
                "tree": "clean", "started_at": "2026-12-28T00:00:00Z",
                "ended_at": "2026-12-28T00:01:00Z", "python": "3.10",
                "expected": list(CLOSED), "legs": legs,
                "artifacts": (artifacts if artifacts is not None
                              else smoke_run.collect(self.root)),
                "not_shown_live": [], "problems": [], "ok": True}
        data.update(changes)
        manifest = self.root / smoke_run.MANIFEST
        manifest.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8", newline="\n")
        (self.root / smoke_run.MANIFEST_DIGEST).write_text(
            "%s  %s\n" % (smoke_run.digest_of(manifest), smoke_run.MANIFEST),
            encoding="utf-8", newline="\n")
        return self.root


class Fixture(unittest.TestCase):
    """One real census reading, and a temporary folder per case."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="smoke-kinds-"))
        out = cls.tmp / "census"
        data = smoke_run.run(out, only=["outbound-scan"],
                             expect=["outbound-scan"])
        cls.census = json.loads(json.dumps(data["legs"][0]["reading"],
                                           default=str))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def bundle(self, name="b"):
        folder = Path(tempfile.mkdtemp(prefix=name + "-", dir=self.tmp)) / "b"
        return Bundle(folder, self.census)


class Hollow(Fixture):
    """Finding 19: eight legs that measured nothing must not verify."""

    def hollow(self):
        bundle = self.bundle()
        legs = [{"id": one, "kind": kind_of(one), "ok": True,
                 "exit": 0, "code": None, "seconds": 0.1,
                 "reading": {"stub": True}} for one in CLOSED]
        (bundle.root / "dummy.txt").write_text("ok\n", encoding="utf-8")
        return bundle.whole(legs=legs)

    def test_a_hollow_bundle_names_every_leg_it_cannot_believe(self):
        answer = smoke_run.verify(self.hollow())
        self.assertFalse(answer["ok"], "a bundle that measured nothing passed")
        joined = " ".join(answer["findings"])
        for leg_id in CLOSED:
            self.assertIn(leg_id, joined,
                          "the hollow leg %s is not named" % leg_id)

    def test_the_command_line_refuses_a_hollow_bundle(self):
        bundle = self.hollow()
        self.assertEqual(smoke_run.main(["verify", "--bundle", str(bundle)]), 1)

    def test_a_mission_leg_with_no_states_is_red(self):
        bundle = self.bundle()
        legs = [self.stubbed(one, bundle) for one in CLOSED]
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_states_missing: mission-github",
                      " ".join(answer["findings"]))

    def stubbed(self, leg_id, bundle):
        one = bundle.leg(leg_id)
        if kind_of(leg_id) == "mission":
            one["reading"] = {"host": "github", "states": {}, "red": []}
        return one

    def test_a_mission_state_that_is_not_green_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        for one in legs:
            if one["id"] == "mission-bitbucket":
                one["reading"]["states"]["kill-page"] = False
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_state_red: mission-bitbucket kill-page",
                      " ".join(answer["findings"]))

    def test_a_fault_leg_that_is_not_red_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        for one in legs:
            if one["id"] == "fault-duplicate-write":
                one["reading"]["red"] = False
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_fault_not_red: fault-duplicate-write",
                      " ".join(answer["findings"]))

    def test_a_fault_that_got_another_answer_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        for one in legs:
            if one["id"] == "fault-unpublished-plan":
                one["reading"]["got"] = "session_started_for_blocked"
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_fault_expected: fault-unpublished-plan",
                      " ".join(answer["findings"]))

    def test_a_census_that_tried_nothing_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        for one in legs:
            if one["id"] == "outbound-scan":
                one["reading"]["tried"] = 0
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_census_tried: outbound-scan",
                      " ".join(answer["findings"]))

    def test_a_census_whose_named_list_differs_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        for one in legs:
            if one["id"] == "outbound-scan":
                one["reading"]["named"] = one["reading"]["named"][:-1]
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_census_named: outbound-scan",
                      " ".join(answer["findings"]))

    def test_a_test_leg_that_states_no_count_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        for one in legs:
            if one["id"] == "cfg2":
                one["reading"] = {"file": "test_gov_settings_gate.py"}
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_ran: cfg2", " ".join(answer["findings"]))

    def test_a_leg_without_its_own_report_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        for one in legs:
            if one["id"] == "app-check":
                one.pop("report")
        bundle.whole(legs=legs)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_report_missing: app-check",
                      " ".join(answer["findings"]))

    def test_a_leg_whose_report_is_not_an_artifact_is_red(self):
        bundle = self.bundle()
        legs = [bundle.leg(one) for one in CLOSED]
        bundle.whole(legs=legs)
        listed = [one for one in smoke_run.collect(bundle.root)
                  if one["path"] != "legs/cfg2/report.json"]
        bundle.whole(legs=legs, artifacts=listed)
        answer = smoke_run.verify(bundle.root)
        self.assertIn("leg_report_unlisted: cfg2",
                      " ".join(answer["findings"]))


class Whole(Fixture):
    """The same checks, on a bundle that measured everything: no finding."""

    def test_a_bundle_that_measured_everything_passes(self):
        answer = smoke_run.verify(self.bundle().whole())
        self.assertTrue(answer["ok"], answer["findings"])


class Counts(unittest.TestCase):
    """Finding 20a: the verdict is the line after `Ran N tests`."""

    SKIPPED = ("Ran 2 tests in 0.001s\n\nOK (skipped=2)\n\n"
               "teardown said OK\n")
    PLAIN = "Ran 2 tests in 0.001s\n\nOK\n"

    def test_a_stray_ok_does_not_hide_a_skip(self):
        self.assertEqual(smoke_run.leg_counts(self.SKIPPED), (2, 2, 0))

    def test_a_stray_ok_does_not_hide_an_expected_failure(self):
        text = ("Ran 1 test in 0.001s\n\nOK (expected failures=1)\n\n"
                "atexit said OK\n")
        self.assertEqual(smoke_run.leg_counts(text), (1, 0, 1))

    def test_a_skip_after_the_run_is_still_a_skip(self):
        self.assertEqual(smoke_run.leg_verdict(0, *smoke_run.leg_counts(
            self.SKIPPED))[0], "tests_skipped")

    def test_a_verdict_before_the_run_is_not_its_verdict(self):
        self.assertEqual(smoke_run.leg_counts("OK\nRan 1 test in 0.001s\n"),
                         (0, 0, 0))

    def test_a_plain_run_is_green(self):
        self.assertEqual(smoke_run.leg_counts(self.PLAIN), (2, 0, 0))
        self.assertEqual(smoke_run.leg_verdict(0, *smoke_run.leg_counts(
            self.PLAIN))[0], None)


if __name__ == "__main__":
    unittest.main()
