#!/usr/bin/env python3
"""GOV-7: the owner is told once that the main branch is red.

Run: python -m unittest test_f49_red_main_page -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_survivors_repair_lane as repair_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402


class Told(GovCase):
    red_head = repair_tests.Base.red_head

    def said(self, governor):
        return [one for one in governor._raw_tracker.comments.get(
                    adapter_doubles.TICKET, ())
                if "main branch is red" in str(one.body)]

    def test_a_red_main_is_one_page_across_ticks_and_a_restart(self):
        governor = self.governor()
        self.red_head(governor)
        self.tick(governor)
        self.assertEqual(len(self.said(governor)), 1)
        self.tick(governor)
        self.assertEqual(len(self.said(governor)), 1)
        held = governor._raw_tracker.comments
        governor.close()
        fresh = self.governor()
        fresh._raw_tracker.comments.update(held)
        self.red_head(fresh)
        self.tick(fresh)
        self.assertEqual(len(self.said(fresh)), 1)


if __name__ == "__main__":
    unittest.main()
