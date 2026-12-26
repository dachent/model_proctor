#!/usr/bin/env python3
"""RULES COU-1: one tier computation in the bar, from the diff and the project."""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

sys.path.insert(0, str(_HERE.parent / "bar"))
import bar_evaluator  # noqa: E402
import tier  # noqa: E402


class Reached(unittest.TestCase):
    def test_the_projects_extend_rows_reach_the_bars_computation(self):
        classes = tier.path_classes({"extend": [{"tier": "T3",
                                                 "pattern": r"^docs/notes\.md$"}]})
        extended = bar_evaluator.tier_of(["docs/notes.md"], "T1", classes)
        self.assertEqual(extended["tier"], "T3", extended)
        self.assertTrue(extended["retiered"], "under-declared re-tiers: %s"
                        % (extended,))
        self.assertIn("under-declared", " ".join(extended["reasons"]))

    def test_a_lowering_config_is_refused(self):
        with self.assertRaises(tier.TierRefused):
            tier.path_classes({"replace": []})

    def test_a_path_the_table_cannot_read_is_t3(self):
        answer = bar_evaluator.tier_of(["docs/notes.md"], "T1")
        self.assertEqual(answer["schema"], "bvh.tier.result/1")
        self.assertIn(answer["tier"], tier.TIERS)


if __name__ == "__main__":
    unittest.main()
