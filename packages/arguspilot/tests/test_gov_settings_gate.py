#!/usr/bin/env python3
"""CFG-2 / MRG-4: the settings the governor read stop a dispatch, at the tick.

`gov/dispatch.py` asks `wiring.settings_verdict` once a tick and `settings_gate`
before any start; the preflight's own rules are well tested, and until this file
no test ticked a governor with a reading that refuses, so the *dispatch* half of
both rows was unproven. Every test here runs the shipped tick over the `fake`
adapter family:

  * `Reading` — a governed ref the code host cannot answer (three tries inside
    the minute, the reading refused) leaves the target undispatched with the
    setting, its reason and its ref named, and a page for it;
  * `Twin` — the same kit with its settings readable starts the lane.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_settings_gate.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402


class Reading(GovCase):
    """A mandatory setting the host will not answer refuses the dispatch."""

    def governor_without_main_settings(self):
        governor = self.governor()
        host = governor._raw_code_host
        answers = host.read_settings

        def read_settings(ref):
            if ref == "main":
                raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the host states nothing for main")
            return answers(ref)

        host.read_settings = read_settings
        return governor

    def test_an_unreadable_mandatory_setting_refuses_the_dispatch(self):
        report = self.tick(self.governor_without_main_settings())
        dispatch = report.dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "refused",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["ref"], "main",
                         dispatch["settings"])
        self.assertTrue(dispatch["settings"]["setting"], dispatch["settings"])
        refused = [one for one in dispatch["refused"]
                   if one.get("target") == "t-1"]
        self.assertEqual(len(refused), 1, dispatch["refused"])
        self.assertEqual(refused[0]["code"], dispatch["settings"]["code"],
                         refused)
        self.assertIn(dispatch["settings"]["setting"],
                      refused[0]["detail"], refused)

    def test_a_reading_about_the_tracker_refuses_too(self):
        governor = self.governor()
        tracker = governor._raw_tracker

        def read_settings():
            raise ifc.InterfaceRefused("TrackerAdapter", "read_settings",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the tracker states nothing")

        tracker.read_settings = read_settings
        report = self.tick(governor)
        dispatch = report.dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "refused",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["setting"], "done_statuses",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["reason"], "unreadable",
                         dispatch["settings"])


class Twin(GovCase):
    """The same kit with a readable project starts its lane."""

    def test_a_readable_project_starts_the_lane(self):
        report = self.tick(self.governor())
        dispatch = report.dispatch
        self.assertEqual(dispatch["settings"]["state"], "ok",
                         dispatch["settings"])
        self.assertEqual([one["target"] for one in dispatch["started"]],
                         ["t-1"], dispatch)


if __name__ == "__main__":
    unittest.main()
