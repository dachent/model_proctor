#!/usr/bin/env python3
"""P5 (S5): drift — the 10-minute read, the retry ladder, one page, the budget.

The reader is handed its read, its page and the answer that says whether a page
condition is open; there is no listener, and no clock of its own that a test
cannot move. The two revoke classes ride on the same read and stay two reasons.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import sys
import unittest

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import drift  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

PRESENT = ifc.SettingView("no_direct_push", "present", "owner only")
CHECKS = ifc.SettingView("required_checks", "present", "required: 2")
OWNED = {"main": {"no_direct_push": "present", "required_checks": "present"},
         "integration/s1": {"required_checks": "present"},
         "release/2": {"required_checks": "present"}}


class Clock:
    def __init__(self, now=1000.0):
        self.now = float(now)
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += float(seconds)


class Feed:
    """The read the reader is handed: answers per ref, and its own failures."""

    def __init__(self, answers=None, fail=0, rate=0):
        self.answers = dict(answers or {})
        self.fail = fail
        self.rate = rate
        self.calls = []

    def __call__(self, ref):
        self.calls.append(ref)
        if self.rate:
            self.rate -= 1
            raise hosts.RateLimited("the host", 5)
        if self.fail:
            self.fail -= 1
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return self.answers.get(ref, [PRESENT, CHECKS])


class Bed:
    def __init__(self, feed=None, expected=None):
        self.clock = Clock()
        self.feed = feed or Feed()
        self.pages = []
        self.open = set()
        self.reader = drift.Reader(
            read=self.feed, page=self._page, posted=lambda key: key in self.open,
            expected=OWNED if expected is None else expected, clock=self.clock,
            sleep=self.clock.sleep)

    def _page(self, reason, key):
        self.pages.append((reason, key))
        self.open.add(key)


class Schedule(unittest.TestCase):
    def test_a_read_every_ten_minutes_and_not_every_tick(self):
        bed = Bed()
        first = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertEqual(first.reads, 1)
        second = bed.reader.tick(now=1030.0, refs=("main",))
        self.assertEqual(second.reads, 0)
        third = bed.reader.tick(now=1000.0 + drift.INTERVAL_S, refs=("main",))
        self.assertEqual(third.reads, 1)
        self.assertEqual(len(bed.feed.calls), 2)

    def test_a_webhook_is_an_argument_and_reads_now(self):
        bed = Bed()
        bed.reader.tick(now=1000.0, refs=("main",))
        one = bed.reader.tick(now=1010.0, refs=("main",), webhook="main")
        self.assertEqual(one.reads, 1)
        self.assertEqual(len(bed.feed.calls), 2)

    def test_no_listener_is_built(self):
        # The module has no socket, server or thread: a webhook is a parameter.
        source = (PKG / "bar" / "drift.py").read_text(encoding="utf-8")
        for banned in ("import socket", "import threading", "http.server",
                       "serve_forever", "HTTPServer"):
            self.assertNotIn(banned, source)


class Retry(unittest.TestCase):
    def test_three_tries_inside_the_minute_then_once_a_minute(self):
        bed = Bed(feed=Feed(fail=99))
        one = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertEqual(one.reads, 3)
        self.assertEqual(one.codes, ["setting_unknown"])
        again = bed.reader.tick(now=1001.0, refs=("main",), webhook="main")
        self.assertEqual(again.reads, 0)
        self.assertIn("waiting for the next retry",
                      [reason.detail for reason in again.reasons])

    def test_dispatch_comes_back_with_the_first_good_read(self):
        bed = Bed(feed=Feed(fail=2))
        one = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertEqual(one.reads, 3)
        self.assertEqual(one.reasons, ())
        later = bed.reader.tick(now=1000.0 + drift.INTERVAL_S, refs=("main",))
        self.assertEqual(later.reasons, ())
        self.assertEqual(later.reads, 1)

    def test_a_429_backs_off_and_is_counted(self):
        bed = Bed(feed=Feed(rate=1))
        one = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertEqual(one.rate_limited, 1)
        self.assertEqual(bed.clock.slept, [5])
        self.assertEqual(one.reasons, ())
        self.assertEqual(one.reads, 2)

    def test_a_429_that_persists_is_a_reason_after_its_back_off(self):
        bed = Bed(feed=Feed(rate=99))
        one = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertIn("rate_limited", one.codes)
        self.assertEqual(one.rate_limited, 3)

    def test_the_counted_hour_stays_inside_the_budget(self):
        bed = Bed()
        for step in range(7):
            bed.reader.tick(now=1000.0 + step * drift.INTERVAL_S,
                            refs=("main", "integration/s1", "release/2"),
                            webhook="main")
        budget = bed.reader.budget(elapsed_s=3600.0)
        self.assertTrue(budget["inside"], budget)
        self.assertLessEqual(budget["per_hour"], drift.HOURLY_LIMIT)


class Page(unittest.TestCase):
    def test_a_drift_pages_once(self):
        bed = Bed()
        bed.feed.answers["main"] = [
            ifc.SettingView("no_direct_push", "absent", "nobody"),
            CHECKS]
        one = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertIn("setting_absent", one.codes)
        self.assertEqual(len(one.pages), 1)
        again = bed.reader.tick(now=1000.0 + drift.INTERVAL_S, refs=("main",),
                                webhook="main")
        self.assertIn("setting_absent", again.codes)
        self.assertEqual(again.pages, ())
        self.assertEqual(len(bed.pages), 1)

    def test_a_release_ref_fault_is_named_by_ref(self):
        bed = Bed()
        bed.feed.answers["release/2"] = []
        one = bed.reader.tick(now=1000.0, refs=("release/2",))
        self.assertIn("release/2 required_checks",
                      [reason.subject for reason in one.reasons])
        self.assertEqual(one.pages[0].subject, "release/2 required_checks")

    def test_a_setting_that_stays_unreadable_is_unknown_not_absent(self):
        bed = Bed()
        bed.feed.answers["main"] = [
            ifc.SettingView("no_direct_push", "unknown"),
            CHECKS]
        one = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertEqual(one.codes, ["setting_unknown"])

    def test_an_optional_setting_stated_is_reported_not_enforced(self):
        bed = Bed(expected={"main": {"required_checks": "present",
                                     "branch_scan": "not_wanted"}})
        bed.feed.answers["main"] = [
            CHECKS, ifc.SettingView("branch_scan", "present", "on")]
        one = bed.reader.tick(now=1000.0, refs=("main",))
        self.assertEqual(one.codes, [],
                         "an optional setting is reported, and the project runs")
        self.assertEqual([reason.subject for reason in one.optional],
                         ["main branch_scan"])


class Revoke(unittest.TestCase):
    def test_the_two_revokes_are_two_reasons(self):
        bed = Bed()
        one = bed.reader.tick(
            now=1000.0, refs=("main",),
            revokes=(("7", "bvh:bar-approve:7:aaa", "base_moved"),),
            expiring=(("9", "bvh:bar-approve:9:bbb", "grant_expired"),))
        self.assertEqual(sorted(reason.code for reason in one.revokes),
                         ["base_moved", "grant_expired"])
        self.assertEqual([reason.subject for reason in one.revokes], ["7", "9"])

    def test_a_revoke_needs_a_pr_and_a_key(self):
        reason = refusal.make("grant_expired", "7", "key")
        self.assertEqual(reason.kind, "rule")
        self.assertIn("relied on a grant", reason.sentence)


if __name__ == "__main__":
    unittest.main()
