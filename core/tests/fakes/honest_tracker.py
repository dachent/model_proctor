#!/usr/bin/env python3
"""honest_tracker — TEST CODE ONLY: a second tracker that must pass the suite.

Review2 S6: an adapter the suite once refused, kept as a shipped double so the
next change cannot refuse it again. It is a platform as real ones behave:

  * **opaque tokens.** A published plan's version is the platform's own
    (`etag-<n>`), never a number the caller wrote, and it moves on every publish.
  * **a late search.** The first lookup after a write misses for `LAG_SECONDS`
    (300 ms): a real index is behind by a moment, and the suite polls within the
    window the adapter declares (`settle_seconds`).
  * **its own page size** (three), and a **newest-first** run list, which the
    suite does not order.

It reuses the shipped fake for everything else, so the two differ only in the
behaviours a platform may choose. Not part of the product: `test_no_fake_import.py`
refuses an import of this file from a product module.
"""
import itertools
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(os.path.dirname(_HERE))     # core/tests/fakes -> core
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
from fake_tracker import FakeTracker  # noqa: E402

LAG_SECONDS = 0.3
PAGE_SIZE = 3


class HonestTracker(FakeTracker):
    """A tracker with opaque tokens, a late search and its own page size."""

    def __init__(self):
        super().__init__()
        self.page_size = PAGE_SIZE
        self._tokens = itertools.count(1)
        self._late = {}
        self._written = 0

    def contract_seed(self):
        seeds = dict(super().contract_seed())
        # a search that is 300 ms behind needs a window longer than that
        seeds["settle_seconds"] = LAG_SECONDS + 0.2
        return seeds

    # -- opaque tokens -----------------------------------------------------
    def _stored_plan(self, key, plan):
        return ifc.PlanView(plan.locator or "comment:%s-%d" % (key.lower(),
                                                               self._plan_writes + 1),
                            plan.digest, "etag-%d" % next(self._tokens),
                            plan.body)

    # -- the late search ---------------------------------------------------
    def comment(self, key, body, intent_key):
        result = super().comment(key, body, intent_key)
        self._written = time.monotonic()
        self._late[intent_key] = True
        return result

    def set_field(self, key, field, value, expected_version, intent_key):
        result = super().set_field(key, field, value, expected_version,
                                   intent_key)
        self._written = time.monotonic()
        self._late[intent_key] = True
        return result

    def lookup_by_key(self, intent_key):
        # the search is behind for a moment **once**: it catches up inside its
        # own window, so a second lookup already answers
        if self._late.pop(intent_key, False) and time.monotonic() - self._written < LAG_SECONDS:
            self._late[intent_key] = True
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING,
                                       "the search is behind by a moment")
        return super().lookup_by_key(intent_key)

    def read_comments(self, key):
        if self._written and time.monotonic() - self._written < LAG_SECONDS / 2:
            return []          # the listing lags too, for half the window
        return super().read_comments(key)

    def validate_delivery(self, key, expected):
        """A platform validates over its own window — search, listing, validate.

        The three delays the review found one by one are all here at once: the
        search misses, the listing is late, and the validation itself has to wait.
        """
        if not key or expected is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        if expected.key:
            deadline = time.monotonic() + LAG_SECONDS + 0.2
            while True:
                try:
                    found = super().lookup_by_key(expected.key)
                    break
                except ifc.InterfaceRefused:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
            if expected.remote_id and found.remote_id != expected.remote_id:
                raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                           ifc.ADAPTER_UNKNOWN, key)
        return expected
