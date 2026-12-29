#!/usr/bin/env python3
"""The fixture mission's data is checked against the tree (S-E2Ea, deliverable d).

`tests/mission_schema.py` is the validator; this test shows it says yes to the
mission as it ships, and goes red for each kind of break a reviewer would make:
a caller line that does not exist, a council file that is missing, a council
digest that is not the plan's, a variant whose code differs from its fault, and
an unknown key in a state.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_mission_schema.py" -v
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

import mission_schema  # noqa: E402

MISSION = _HERE / "fixtures" / "mission"
REPO = _HERE.parents[2]


def _codes(problems):
    return sorted({one["code"] for one in problems})


class TheMissionAsItShips(unittest.TestCase):
    def test_the_mission_validates(self):
        problems = mission_schema.validate()
        self.assertEqual(problems, [], problems)

    def test_every_state_names_a_caller_that_exists(self):
        problems = mission_schema.validate()
        self.assertFalse([one for one in problems
                          if one["code"].startswith("caller_")], problems)


class Mutants(unittest.TestCase):
    """One break of each kind; each is named by the validator, never raised."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mission-schema-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "mission"
        shutil.copytree(str(MISSION), str(self.root))
        self.mission_path = self.root / "mission.json"

    def edit(self, change):
        body = json.loads(self.mission_path.read_text(encoding="utf-8"))
        change(body)
        self.mission_path.write_text(json.dumps(body, indent=1), encoding="utf-8")

    def test_a_caller_line_past_the_file_is_named(self):
        def change(body):
            body["states"][0]["caller"] = "packages/arguspilot/ops.py:999999"
        self.edit(change)
        problems = mission_schema.validate(self.mission_path, REPO)
        self.assertIn("caller_line", _codes(problems), problems)

    def test_a_missing_council_file_is_named(self):
        (self.root / "council" / "pass.json").unlink()
        problems = mission_schema.validate(self.mission_path, REPO)
        self.assertIn("unreadable", _codes(problems), problems)

    def test_a_council_digest_that_is_not_the_plans_is_named(self):
        path = self.root / "council" / "pass.json"
        case = json.loads(path.read_text(encoding="utf-8"))
        case["artifact"]["sha256"] = "0" * 64
        path.write_text(json.dumps(case), encoding="utf-8")
        problems = mission_schema.validate(self.mission_path, REPO)
        self.assertIn("digest", _codes(problems), problems)

    def test_a_variant_code_that_differs_from_its_fault_is_named(self):
        path = self.root / "variants" / "duplicate-write.json"
        variant = json.loads(path.read_text(encoding="utf-8"))
        variant["red_code"] = "some_other_code"
        path.write_text(json.dumps(variant), encoding="utf-8")
        problems = mission_schema.validate(self.mission_path, REPO)
        self.assertIn("mismatch", _codes(problems), problems)

    def test_an_unknown_state_key_is_named(self):
        def change(body):
            body["states"][0]["surprise"] = True
        self.edit(change)
        problems = mission_schema.validate(self.mission_path, REPO)
        self.assertIn("unknown_key", _codes(problems), problems)


if __name__ == "__main__":
    unittest.main()
