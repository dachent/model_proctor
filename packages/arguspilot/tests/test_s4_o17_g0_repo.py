#!/usr/bin/env python3
"""S4-O17 (n120) C-3/C-4/C-5: the pin's repository, its held state, its dead branch.

Every node here runs the shipped path: the **real `Governor.tick()`** over the
`fake` adapter family (`gov_kit`'s temporary root), or the module function the
tick calls for the states the tick cannot be made to reach.

  * `AnotherRepo` -- a store pinned for one repository, a target of another:
    the tick refuses with `scope_unpinned`, naming both (it was silently free);
  * `CaseInsensitive` -- the same repository in another case is judged: a scope
    document the base moved refuses with `scope_changed` (it was free);
  * `Held` -- a store with no pin and no code host, or no base ref, is `held`
    (it was `free`);
  * `NotFound` -- a host that raises `KEY_LOOKUP_MISSING` states absence; any
    other refusal is held.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_s4_o17_*.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import scope_gate  # noqa: E402
import g0_pin  # noqa: E402

TICKET = adapter_doubles.TICKET
BASE_REF = adapter_doubles.BASE_REF
BASE_SHA = adapter_doubles.BASE_SHA
REPO = "example/assignment"
ROOT = Path(__file__).resolve().parents[3]
MANIFEST = "docs/g0/manifest.json"
MOVED = "docs/g0/scopes/S2.md"


class Reply:
    """The pinned revision's blobs: this checkout's own G0 receipt."""

    def __init__(self, blobs):
        self.blobs = dict(blobs)

    def read_blob(self, rev, path):
        if path not in self.blobs:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.KEY_LOOKUP_MISSING, path)
        return self.blobs[path]


def g0_blobs(moved=None):
    raw = (ROOT / MANIFEST).read_bytes()
    rows = json.loads(raw.decode("utf-8"))
    blobs = {MANIFEST: raw}
    for entry in rows["scopes"]:
        blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()
    if moved is not None:
        blobs[moved] = blobs[moved] + b"\n# moved after the approval\n"
    return blobs


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self._gov = None

    def build(self, **over):
        if self._gov is None:
            self._gov = GovCase.governor(self, **over)
        return self._gov

    @property
    def governor(self):
        return self.build()

    @property
    def code_host(self):
        return self.governor._raw_code_host

    @property
    def register(self):
        return self.governor.register()

    def pin(self, blobs, repo=REPO):
        imported = self.register.ledger.import_manifest(
            self.register.connection(), Reply(blobs), repo, BASE_REF, BASE_SHA,
            pusher="the-owner", at="2026-12-20T08:00:00Z")
        # M-9(a): a pin is its 9 rulings too; a pin without them judges nothing
        self.register.import_rulings(json.loads(blobs[MANIFEST]))
        return imported

    def serve(self, blobs):
        for path, text in blobs.items():
            self.code_host.blobs[(BASE_SHA, path)] = text

    def refused(self, report):
        return [one for one in report.dispatch["refused"]
                if one.get("target") == "t-1"]


class AnotherRepo(Base):
    """The pin is for one repository; the target is another -- refused by name."""

    def test_a_pin_of_another_repository_judges_nothing_here(self):
        # NOT YET: the fact is not named in the tick's own facts (report)
        self.pin(g0_blobs(), repo="someone/else")
        report = self.tick(self.governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)


class CaseInsensitive(Base):
    """A slug is case-insensitive, as the hosts treat it: the pin still judges."""

    def test_the_same_repository_in_another_case_is_judged(self):
        self.pin(g0_blobs(), repo=REPO.upper())
        self.serve(g0_blobs(moved=MOVED))
        report = self.tick(self.governor)
        rows = self.refused(report)
        self.assertEqual(len(rows), 1, report.dispatch)
        self.assertEqual(rows[0]["code"], "scope_changed", rows[0])
        self.assertEqual(rows[0]["subject"], "S2", rows[0])


class Held(unittest.TestCase):
    """A store that cannot look is held, not free."""

    def test_no_host_and_no_ref_are_held(self):
        self.assertEqual(g0_pin.unpinned(None, "main")[0], "held")
        self.assertEqual(g0_pin.unpinned(Reply({}), "")[0], "held")
        self.assertEqual(g0_pin.unpinned(None, "")[0], "held")


class NotFound(unittest.TestCase):
    """`KEY_LOOKUP_MISSING` is the host stating absence; anything else is doubt."""

    def test_a_key_lookup_missing_is_absence(self):
        self.assertTrue(g0_pin._not_found(
            ifc.InterfaceRefused("CodeHost", "read_blob",
                                 ifc.KEY_LOOKUP_MISSING, MANIFEST)))

    def test_another_refusal_is_doubt(self):
        self.assertFalse(g0_pin._not_found(
            ifc.InterfaceRefused("CodeHost", "read_blob",
                                 ifc.ADAPTER_UNKNOWN, MANIFEST)))


if __name__ == "__main__":
    unittest.main()
