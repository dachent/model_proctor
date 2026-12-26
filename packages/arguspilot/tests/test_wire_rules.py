#!/usr/bin/env python3
"""RULES point 4 (GOV-6, plan 3.4): the governor's own write asks its class cap."""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import quota  # noqa: E402


class WriteCap(GovCase):
    def test_a_backup_over_its_class_cap_is_refused_and_pages(self):
        saved = dict(quota.CLASS_CAPS)
        quota.CLASS_CAPS["custody_total"] = 1
        self.addCleanup(lambda: quota.CLASS_CAPS.update(saved))
        governor = self.governor()
        report = self.tick(governor)
        self.assertEqual(report.backup["state"], "refused", report.backup)
        self.assertIn("custody_total", report.backup["detail"])
        self.assertEqual([one for one in Path(
            governor.backups_folder).glob("*") if one.is_file()], [],
            "nothing was written over the cap")

    def test_a_backup_under_its_cap_is_taken(self):
        governor = self.governor()
        report = self.tick(governor)
        self.assertNotEqual(report.backup.get("state"), "refused", report.backup)


if __name__ == "__main__":
    unittest.main()
