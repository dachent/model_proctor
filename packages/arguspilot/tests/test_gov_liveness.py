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

import interfaces as ifc  # noqa: E402
import liveness  # noqa: E402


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


class Artifact(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s7a-live-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def test_done_without_its_artifact_is_refused(self):
        (self.tmp / "receipt.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(liveness.LivenessRefused) as caught:
            liveness.require_artifact({"lane": "s1/lane"}, {})
        self.assertEqual(caught.exception.code, ifc.RECEIPT_INCOMPLETE)
        with self.assertRaises(liveness.LivenessRefused) as caught:
            liveness.require_artifact({"lane": "s1/lane", "artifact": "r"},
                                      {"r": str(self.tmp / "gone.json")})
        self.assertEqual(caught.exception.code, ifc.RECEIPT_INCOMPLETE)
        found = liveness.require_artifact(
            {"lane": "s1/lane", "artifact": "receipt"},
            {"receipt": str(self.tmp / "receipt.json")})
        self.assertEqual(found["artifact"], "receipt")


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
