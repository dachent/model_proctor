#!/usr/bin/env python3
"""P4 (S7a-A): progress, watches and what a completion may stand on (GOV-2).

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG / "gov"))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import liveness  # noqa: E402

TICKET = adapter_doubles.TICKET
REPO = "example/assignment"


def a_turn(**over):
    base = dict(lane="s1/lane", turn_id="turn-1", started_at=1000.0,
                last_progress_at=1000.0)
    base.update(over)
    return liveness.Turn(**base)


class Counter(unittest.TestCase):
    def test_in_progress_without_progress_is_flagged_in_five_minutes(self):
        turn = a_turn()
        self.assertIsNone(liveness.flag(turn, 1299.9),
                          "the flag came before five minutes")
        flagged = liveness.flag(turn, 1300.0)
        self.assertIsNotNone(flagged, "no flag at five minutes")
        self.assertEqual(flagged["page"], "missed_progress")
        self.assertEqual(flagged["lane"], "s1/lane")
        self.assertEqual(flagged["window_s"], 300.0)
        self.assertEqual(liveness.flag(turn.moved(1250.0), 1300.0), None,
                         "progress did not move the window")
        self.assertEqual(liveness.flag(turn.ended(1100.0), 1300.0), None,
                         "an ended turn is not in progress")


class Artifact(GovCase):
    """GOV-2's artifact half, through the call that ships (`dispatch.ask_done`).

    A completion is the artifact and nothing else: the branch at the verified
    commit and an open pull request at its head (`complete_lane`), read from the
    code host before the Done ask is recorded. The file-on-disk map the module
    used to demand was a second, plan-less notion of "artifact" that no caller
    had; the receipt the closure record demands at the landed tree is S6's
    boundary, later than this one.
    """

    def test_done_without_its_artifact_is_refused(self):
        governor = self.governor()
        host = governor._raw_code_host
        kwargs = dict(code_host=host, leases=governor.leases(), repo=REPO,
                      base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
                      branch="step/lane-a",
                      verified_sha=adapter_doubles.HEAD_SHA,
                      acceptance=governor.tracker.read_ticket(TICKET).body)
        gov_kit.refused(self, dispatch.ask_done, ifc.ADAPTER_UNKNOWN,
                        governor.store(), self.conn, TICKET, **kwargs)
        host.create_branch("step/lane-a", adapter_doubles.HEAD_SHA, "bvh:1")
        gov_kit.refused(self, dispatch.ask_done, ifc.ADAPTER_UNKNOWN,
                        governor.store(), self.conn, TICKET, **kwargs)
        host.open_pr("step/lane-a", adapter_doubles.BASE_REF, "the lane", "b",
                     "bvh:2")
        body = dispatch.ask_done(governor.store(), self.conn, TICKET, **kwargs)
        self.assertEqual(body["state"], "open", body)
        self.assertEqual(body["pr"], 1, body)
        self.assertEqual(dispatch.asks(self.conn)[TICKET]["state"], "open")


class Turn(unittest.TestCase):
    def test_a_wrapper_that_exits_while_its_child_runs_is_not_complete(self):
        turn = a_turn().ended(1010.0)
        self.assertIsNone(liveness.complete(turn),
                          "no child list read as 'no children'")
        self.assertTrue(liveness.complete(turn, alive_children=[]))
        self.assertFalse(liveness.complete(turn, alive_children=[object()]),
                         "the wrapper's exit read as complete")
        self.assertFalse(liveness.complete(a_turn(), alive_children=[]),
                         "a turn that has not ended read as complete")


class Row657(unittest.TestCase):
    def test_each_sentence_has_its_own_case(self):
        """The sentences of row 657 that these modules own, one case each.

        A wrapper that exits while its child runs is not complete; a turn ended
        with an open dependency and no watch is resumed once; its watched twin
        sleeps until the event; a watch that dies silently wakes its lane at the
        deadline; a stop by image name is refused; a Git Bash process number is
        refused; a 429 resumes in the same session; a permanent refusal is held.
        The hanging call and the dead tree are P1's and P2's, the lost-reply
        prompt is P3's (`test_session_host.Row662`), and the stop's own
        read-back is `test_gov_stop.ReadBack`; none is claimed here.
        """
        import retry
        import stop

        ended = a_turn(open_dependencies=("ticket-b",)).ended(1010.0)
        watched = liveness.Turn(**{**ended.__dict__, "watch":
                                   liveness.Watch(lane="s1/lane",
                                                  deadline=2000.0)})
        outcomes = {
            "wrapper exits, child runs": liveness.complete(
                ended, alive_children=["pid"]),
            "open dependency, no watch": liveness.resume(ended, 1020.0),
            "watch dies silently": liveness.watch_due(
                [liveness.Watch(lane="s1/lane", deadline=2000.0,
                                watcher_alive=False)], 2001.0),
            "a 429 resumes in its session": retry.resumed_session(
                "hs-1", retry.decide({"status": 429}, 0)),
            "a permanent refusal is held": retry.decide({"status": 403}, 0),
        }
        watched_sleeps = liveness.resume(watched, 1900.0)
        resumed_once = liveness.Turn(**{**ended.__dict__, "resumed": 1})
        resumed_twice = liveness.resume(resumed_once, 1030.0)
        seen_watch = liveness.Watch(lane="s1/lane", deadline=1000.0,
                                    event="landed")
        seen_fires = liveness.watch_due([seen_watch], 2001.0)
        with self.assertRaises(stop.StopRefused) as by_name:
            stop.target("python.exe")
        with self.assertRaises(stop.StopRefused) as by_number:
            stop.target(4321)
        outcomes["a stop by image name"] = by_name.exception.code
        outcomes["a Git Bash process number"] = by_number.exception.code
        for sentence, outcome in outcomes.items():
            self.assertIsNotNone(outcome, sentence)
        self.assertFalse(outcomes["wrapper exits, child runs"])
        self.assertIsNone(watched_sleeps,
                          "the watched twin was resumed instead of waiting")
        self.assertIsNone(resumed_twice, "the turn was resumed twice")
        self.assertEqual(seen_fires, [],
                         "a watch whose event was seen fired anyway")
        held = outcomes["a permanent refusal is held"]
        self.assertTrue(held["hold"] and not held["retry"])
        self.assertEqual(by_name.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(by_number.exception.code, ifc.REQUEST_INVALID)
        self.assertEqual(len({id(one) for one in outcomes.values()}), 7,
                         "two sentences share one outcome")
