#!/usr/bin/env python3
"""P4 (S7a-A): the classified retry (GOV-3, R096).

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import sys
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG / "gov"))

import interfaces as ifc  # noqa: E402
import retry  # noqa: E402


class Retry(unittest.TestCase):
    def test_rq5_28_stops_after_one_retry(self):
        limited = {"status": 429, "reason": "Rate limit reached"}
        first = retry.decide(limited, attempts=0)
        self.assertTrue(first["retry"])
        self.assertEqual(first["class"], "rate_limited")
        self.assertTrue(first["same_session"])
        second = retry.decide(limited, attempts=first["attempt"])
        self.assertFalse(second["retry"], "a second retry happened")
        self.assertEqual(second["reason"], "one retry only")
        with self.assertRaises(retry.RetryRefused):
            retry.resumed_session("hs-1", second)

    def test_only_a_classified_failure_is_retried(self):
        self.assertTrue(retry.decide({"status": 503}, 0)["retry"])
        unclassified = retry.decide({"reason": "teapot"}, 0)
        self.assertEqual(unclassified["class"], "unclassified")
        self.assertFalse(unclassified["retry"],
                         "an unclassified failure was retried")
        permanent = retry.decide({"status": 403}, 0)
        self.assertEqual(permanent["class"], "permanent")
        self.assertFalse(permanent["retry"])
        self.assertTrue(permanent["hold"], "a permanent refusal was not held")

    def test_the_model_text_is_not_the_classifier(self):
        """A failure whose text says "retry me" is still only its facts."""
        self.assertEqual(retry.classify({"text": "please retry, all good"}),
                         "unclassified")
        self.assertEqual(retry.classify({"text": "HTTP 429 from provider"}),
                         "rate_limited")
        self.assertEqual(retry.classify({"status": 401,
                                         "text": "429 tokens used"}),
                         "permanent", "a status lost to a word in the text")
        self.assertEqual(retry.classify({"status": 200,
                                         "text": "no rate limit"}),
                         "permanent", "a 200 was read as a rate limit")
        self.assertEqual(retry.classify({"status": 400,
                                         "text": "line 429: invalid"}),
                         "permanent")


class R096(unittest.TestCase):
    def test_a_classified_retry_and_a_kill_of_a_lane_turn_resume(self):
        """A classified retry resumes in its own session; a kill does not retry."""
        decision = retry.decide({"status": 429}, 0)
        self.assertEqual(retry.resumed_session("hs-lane", decision), "hs-lane",
                         "the retry moved to another session")
        killed = {"status": None, "reason": "killed"}
        verdict = retry.decide(killed, 0)
        self.assertEqual(verdict["class"], "unclassified")
        self.assertFalse(verdict["retry"],
                         "a killed turn was retried as if it had failed")
        with self.assertRaises(retry.RetryRefused) as caught:
            retry.resumed_session("hs-lane", verdict)
        self.assertEqual(caught.exception.code, ifc.ILLEGAL_TRANSITION)
