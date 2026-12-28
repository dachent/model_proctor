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

    def answer(self, setting, state, value):
        """The kit's own words, one view replaced by the platform's answer."""
        governor = self.governor()
        tracker = governor._raw_tracker
        answers = tracker.read_settings

        def read_settings():
            views = list(answers())
            return [ifc.SettingView(one.name, state, value)
                    if one.name == setting else one for one in views]

        tracker.read_settings = read_settings
        return governor

    def assert_refused(self, report, setting, reason):
        dispatch = report.dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "refused",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["setting"], setting,
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["reason"], reason,
                         dispatch["settings"])
        refused = [one for one in dispatch["refused"]
                   if one.get("target") == "t-1"]
        self.assertEqual(len(refused), 1, dispatch["refused"])
        self.assertEqual(refused[0]["state"], "refused", refused)
        self.assertIn(setting, refused[0]["detail"], refused)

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

    def test_an_absent_setting_refuses_the_dispatch(self):
        """CFG-2: absent is a state the platform answers, not a missing ref."""
        report = self.tick(self.answer("done_statuses", "absent", ""))
        self.assert_refused(report, "done_statuses", "absent")

    def test_a_setting_whose_outcome_is_not_shown_is_unknown_and_refuses(self):
        """CFG-2 R22: readable with its outcome not shown is UNKNOWN, and
        UNKNOWN refuses dispatch."""
        report = self.tick(self.answer("done_statuses", "unknown", ""))
        self.assert_refused(report, "done_statuses", "unknown")

    def test_a_drifted_done_set_refuses_the_dispatch(self):
        """MRG-4/CFG-2: the platform's done words are not the project's."""
        report = self.tick(self.answer("done_statuses", "present",
                                       "Done\nWon't Do"))
        self.assert_refused(report, "done_statuses", "drifted")
        self.assertIn("not the config's",
                      report.dispatch["settings"]["detail"], report.dispatch)


class Retried(GovCase):
    """MRG-4 R24 (S3-N7 r14): three tries inside the tick, then once a minute.

    A setting that cannot be read is tried three times within the minute before
    it counts as UNKNOWN -- and a single failed read is not one: the second try
    answers and dispatch goes on. After a refusal, the cadence's own bound
    (`SETTINGS_RETRY_S`) makes the next reading one try a minute.
    """

    def governor_failing(self, times, ref="main"):
        governor = self.governor()
        host = governor._raw_code_host
        answers = host.read_settings
        left = {"n": int(times)}

        def read_settings(one):
            if one == ref and left["n"] > 0:
                left["n"] -= 1
                raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the host states nothing for main")
            return answers(one)

        host.read_settings = read_settings
        return governor, left

    def test_one_failed_read_is_retried_inside_the_tick(self):
        governor, left = self.governor_failing(1)
        dispatch = self.tick(governor).dispatch
        self.assertEqual([one["target"] for one in dispatch["started"]],
                         ["t-1"], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "ok", dispatch["settings"])
        self.assertEqual(dispatch["settings"]["tries"].get("main"), 2,
                         dispatch["settings"].get("tries"))
        self.assertEqual(left["n"], 0)

    def test_three_failures_stop_dispatch_and_record_the_count(self):
        governor, left = self.governor_failing(99)
        dispatch = self.tick(governor).dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "refused",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["tries"].get("main"), 3,
                         dispatch["settings"].get("tries"))
        self.assertEqual(left["n"] < 99, True, left)

    def test_the_first_good_read_after_a_refusal_is_one_try_and_starts(self):
        import gov.wiring as wiring
        self.addCleanup(setattr, wiring, "SETTINGS_RETRY_S",
                        wiring.SETTINGS_RETRY_S)
        wiring.SETTINGS_RETRY_S = 0              # the minute has passed
        governor, left = self.governor_failing(99)
        self.assertEqual(self.tick(governor).dispatch["started"], [])
        left["n"] = 0                            # the host answers again
        dispatch = self.tick(governor).dispatch
        self.assertEqual([one["target"] for one in dispatch["started"]],
                         ["t-1"], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "ok", dispatch["settings"])
        self.assertEqual(dispatch["settings"]["tries"].get("main"), 1,
                         dispatch["settings"].get("tries"))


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
