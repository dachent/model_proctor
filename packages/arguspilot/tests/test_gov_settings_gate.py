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


def set_on_wiring(case, name, value):
    """Set one module constant where the tick will read it.

    `gov/` puts itself on `sys.path`, so `gov/wiring.py` is reachable as both
    `wiring` and `gov.wiring`: two module objects, and the tick uses the flat
    one. A constant set on one of them is a constant the tick never sees, so a
    test that patches a cadence sets every module object of that file and
    restores each of them.
    """
    import sys
    import gov.wiring as as_package
    import wiring as as_flat
    modules = {as_package, as_flat} | {
        one for key, one in list(sys.modules.items())
        if key.endswith("wiring") and one is not None}
    for module in modules:
        case.addCleanup(setattr, module, name,
                        getattr(module, name, None))
        setattr(module, name, value)
    return value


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


class NotWanted(GovCase):
    """CFG-2 / S3-O67: the project's own "not wanted" list reaches the tick.

    `settings.not_wanted` is the project config key (validated in
    `core/project_config`); the shipped tick hands it to the reading, and a
    mandatory setting named there refuses the start **by name**. The setting
    stays mandatory: the list refuses it, it never takes the check out of the
    reading.
    """

    def project(self, settings):
        import copy
        body = copy.deepcopy(gov_kit.PROJECT)
        body["settings"] = settings
        return body

    def test_a_setting_the_project_states_as_not_wanted_refuses_the_dispatch(self):
        report = self.tick(self.governor(project=self.project(
            {"release_refs": [], "not_wanted": ["done_statuses"]})))
        dispatch = report.dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "refused",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["setting"], "done_statuses",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["reason"], "not_wanted",
                         dispatch["settings"])
        refused = [one for one in dispatch["refused"]
                   if one.get("target") == "t-1"]
        self.assertEqual(len(refused), 1, dispatch["refused"])
        self.assertIn("done_statuses", refused[0]["detail"], refused)

    def test_the_same_project_without_the_list_dispatches(self):
        # the twin: the list is the cause, and nothing else moved
        report = self.tick(self.governor(project=self.project(
            {"release_refs": []})))
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)

    def test_a_not_wanted_name_the_preflight_does_not_read_is_refused_by_name(self):
        # the config is refused where the governor reads it, before any tick:
        # the key exists, and the name is what is wrong -- named in the refusal
        import tick
        with self.assertRaises(tick.GovRefused) as caught:
            self.governor(project=self.project(
                {"release_refs": [], "not_wanted": ["no_such_setting"]}))
        self.assertEqual(getattr(caught.exception, "code", None),
                         "schema_refused", caught.exception)
        text = str(caught.exception)
        self.assertIn("no_such_setting", text)
        self.assertIn("not a setting the preflight reads", text)

    def test_a_not_wanted_that_is_not_a_list_is_refused(self):
        import tick
        with self.assertRaises(tick.GovRefused) as caught:
            self.governor(project=self.project(
                {"release_refs": [], "not_wanted": "done_statuses"}))
        self.assertEqual(getattr(caught.exception, "code", None),
                         "schema_refused", caught.exception)
        self.assertIn("a list of setting names", str(caught.exception))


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
        set_on_wiring(self, "SETTINGS_RETRY_S", 0)   # the minute has passed
        governor, left = self.governor_failing(99)
        self.assertEqual(self.tick(governor).dispatch["started"], [])
        left["n"] = 0                            # the host answers again
        dispatch = self.tick(governor).dispatch
        self.assertEqual([one["target"] for one in dispatch["started"]],
                         ["t-1"], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "ok", dispatch["settings"])
        self.assertEqual(dispatch["settings"]["tries"].get("main"), 1,
                         dispatch["settings"].get("tries"))


class Narrow(GovCase):
    """MRG-4 R24: only a read that **could not be made** is retried each minute.

    A refusal has five reasons; `unreadable`/`unknown` are a reading that did not
    happen, and R24's "then once a minute" is theirs. A reading that answered —
    `drifted`, `absent`, `not_wanted` — stands on the ten-minute cadence. The
    scene counts the host's own reads, so "not due" is shown by no read, not by a
    body that claims it.
    """

    def reading(self, governor, monkey="code"):
        """A counter on the adapter that answers the settings."""
        target = governor._raw_code_host if monkey == "code" \
            else governor._raw_tracker
        calls = {"n": 0}
        if monkey == "code":
            answers = target.read_settings

            def read_settings(ref):
                calls["n"] += 1
                return answers(ref)
        else:
            answers = target.read_settings

            def read_settings():
                calls["n"] += 1
                return answers()
        target.read_settings = read_settings
        return calls

    def drifted(self, governor):
        """A done set the platform states and the config does not: a read happened."""
        tracker = governor._raw_tracker
        answers = tracker.read_settings

        def read_settings():
            return [ifc.SettingView(one.name, "present", "Done\nWon't Do")
                    if one.name == "done_statuses" else one
                    for one in answers()]

        tracker.read_settings = read_settings
        return governor

    def unreadable(self, governor):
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

    def test_a_drift_waits_the_ten_minute_interval(self):
        governor = self.drifted(self.governor())
        calls = self.reading(governor, "tracker")
        first = self.tick(governor).dispatch["settings"]
        self.assertEqual(first["state"], "refused", first)
        self.assertEqual(first["reason"], "drifted", first)
        after_first = calls["n"]
        second = self.tick(governor).dispatch["settings"]
        self.assertEqual(second["state"], "refused", second)
        self.assertIn("bound 600s", second["why"], second)
        self.assertEqual(calls["n"], after_first, "a drift was read again early")

    def test_an_unreadable_reading_is_tried_again_after_a_minute(self):
        governor = self.unreadable(self.governor())
        calls = self.reading(governor, "code")
        first = self.tick(governor).dispatch["settings"]
        self.assertEqual(first["state"], "refused", first)
        self.assertEqual(first["reason"], "unreadable", first)
        after_first = calls["n"]
        second = self.tick(governor).dispatch["settings"]
        self.assertEqual(second["state"], "refused", second)
        self.assertIn("bound 60s", second["why"], second)
        self.assertEqual(calls["n"], after_first, "a minute had not passed")
        # the minute passes: the reading is made again, with the one try
        set_on_wiring(self, "SETTINGS_RETRY_S", 0)
        third = self.tick(governor).dispatch["settings"]
        self.assertEqual(third["state"], "refused", third)
        self.assertGreater(calls["n"], after_first, "the retry was not made")
        self.assertEqual(third["tries"].get("main"), 1, third.get("tries"))


class Twin(GovCase):
    """The same kit with a readable project starts its lane."""

    def test_a_readable_project_starts_the_lane(self):
        report = self.tick(self.governor())
        dispatch = report.dispatch
        self.assertEqual(dispatch["settings"]["state"], "ok",
                         dispatch["settings"])
        self.assertEqual([one["target"] for one in dispatch["started"]],
                         ["t-1"], dispatch)


class Clock:
    """A wall clock that moves only when a stand-in spends a budget on the wire."""

    def __init__(self):
        self.seconds = 0.0

    def __call__(self):
        return self.seconds

    def spend(self, seconds):
        self.seconds += float(seconds)


class Hung(GovCase):
    """MRG-4 R24 (S3-N7 r15): a host that never answers costs one deadline.

    Measured over the real tick. The kit runs the `fake` family, so the exchange
    that would hang is stood in for by a read that spends the shipped
    transport's own budget (`http_transport.DEFAULT_TIMEOUT_S`, 30 s) of a fake
    clock and answers nothing: what the tick spent is that clock's seconds,
    against the tick's own numbers read from the shipped code -- the 30 s
    cadence (`gov/TICK_SECONDS`), the 60 s the state snapshot goes stale at
    (`core/state_service.py`), and the stale-tick alarm 900 s
    (`gov/deadman.STALE_AFTER_S`).
    """

    def dead(self, governor, clock, cost):
        host = governor._raw_code_host
        tracker = governor._raw_tracker

        def host_read(ref):
            self.calls.append(("code:" + ref, round(clock.seconds, 1)))
            clock.spend(cost)
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the exchange did not finish within %gs"
                                       % cost)

        def tracker_read():
            self.calls.append(("tracker", round(clock.seconds, 1)))
            clock.spend(cost)
            raise ifc.InterfaceRefused("TrackerAdapter", "read_settings",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the exchange did not finish within %gs"
                                       % cost)

        host.read_settings = host_read
        tracker.read_settings = tracker_read

    def project(self):
        """The kit's project with one release ref: two refs on the code host."""
        import json
        body = json.loads(json.dumps(gov_kit.PROJECT))
        body["settings"]["release_refs"] = ["refs/heads/release/1.0"]
        return body

    def with_clock(self):
        """Hand the same clock to `wiring` under every name it is imported by."""
        clock = Clock()
        set_on_wiring(self, "SETTINGS_NOW", clock)
        return clock

    def test_a_dead_code_host_and_tracker_cost_two_deadlines(self):
        import deadman
        import http_transport
        import gov
        clock = self.with_clock()
        governor = self.governor(project=self.project())
        self.calls = []
        self.dead(governor, clock, http_transport.DEFAULT_TIMEOUT_S)
        dispatch = self.tick(governor).dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["settings"]["state"], "refused",
                         dispatch["settings"])
        self.assertEqual(dispatch["settings"]["reason"], "unreadable",
                         dispatch["settings"])
        tries = dispatch["settings"]["tries"]
        self.assertEqual(tries.get("main"), 2, (tries, self.calls))
        self.assertEqual(tries.get("refs/heads/release/1.0"), 0,
                         (tries, self.calls))
        self.assertGreater(
            clock.seconds, gov.TICK_SECONDS,
            "a dead platform makes one tick %gs long, past its %gs cadence"
            % (clock.seconds, gov.TICK_SECONDS))
        self.assertLessEqual(
            clock.seconds, 2 * 60 + 2,
            "one tick spent %gs on two dead hosts (two deadlines, not six): %s"
            % (clock.seconds, self.calls))
        # the tick's second settings answer is the reading just made, not a new
        # one: the cadence's stamp is now readable, so a refused reading is not
        # read again inside the minute (four exchanges, not eight)
        self.assertEqual(self.calls, [("code:main", 0.0), ("code:main", 30.0),
                                      ("tracker", 60.0), ("tracker", 90.0)],
                         self.calls)
        self.assertLess(clock.seconds, deadman.STALE_AFTER_S,
                        "the alarm at %gs must stay far away" % clock.seconds)

    def test_the_same_tick_with_hosts_that_answer_costs_nothing(self):
        clock = self.with_clock()
        governor = self.governor(project=self.project())
        dispatch = self.tick(governor).dispatch
        self.assertEqual(dispatch["settings"]["state"], "ok",
                         dispatch["settings"])
        self.assertEqual([one["target"] for one in dispatch["started"]],
                         ["t-1"], dispatch)
        self.assertEqual(clock.seconds, 0.0, clock.seconds)


if __name__ == "__main__":
    unittest.main()
