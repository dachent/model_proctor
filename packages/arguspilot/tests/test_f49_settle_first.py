#!/usr/bin/env python3
"""F-49#3: the tick settles crashed writes before it reads the model catalog.

LED-4: a write whose reply was never read leaves its intent open, and
`wiring.settle_writes` is the one caller that looks such a key up again — a row
nothing settles stays open for ever. The tick's dispatch stage read the model
catalog first and returned on a catalog it could not read (`no_roster`, "no
roster means no start"): that early return skipped the settle, so a governor
whose catalog is broken never settles any crashed write, however long it runs.

This node leaves a page open by a killed writer (its holder is dead, so the
settle's own look-up is the one that settles it), makes the catalog answer
nothing, and drives one real `Governor.tick()`. The stage still answers
`no_roster`, and the row is settled anyway: the settle is not a thing the
catalog's answer may withhold.

The cut this file was written against — `gov/dispatch.py`: the settle called
after the two `no_roster` returns instead of before the catalog read — leaves
the row `WRITTEN`.

Run: python -m unittest test_f49_settle_first -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_gov_settle as settle_tests  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import dispatch  # noqa: E402


class SettleFirst(GovCase):
    """One crashed page write, one unreadable catalog, one tick."""

    _page_left_open = settle_tests.PageSettle._page_left_open
    _state_of = settle_tests.PageSettle._state_of

    def unreadable_catalog(self):
        """The catalog as its own process, answering nothing (exit 3)."""
        path = Path(self.roots.tmp) / "catalog-broken.py"
        path.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
        saved = dispatch.CATALOG
        dispatch.CATALOG = str(path)
        self.addCleanup(setattr, dispatch, "CATALOG", saved)
        return path

    def test_a_catalog_that_cannot_be_read_still_settles_a_crashed_write(self):
        governor = self.governor(roster=[])
        key, _lease = self._page_left_open(governor)
        self.assertEqual(self._state_of(key), "WRITTEN",
                         "the fixture's write was not left open")
        self.unreadable_catalog()
        body = self.tick(governor).dispatch or {}
        self.assertEqual(body.get("state"), "no_roster",
                         "the tick did not stop on the catalog: %r" % (body,))
        self.assertEqual(self._state_of(key), "CONFIRMED",
                         "a crashed write was never settled because the catalog "
                         "could not be read: %r"
                         % ((body.get("settled_writes"),),))
        settled = body.get("settled_writes") or {}
        self.assertEqual(settled.get("state"), "swept",
                         "the tick does not carry its settle: %r" % (body,))
        self.assertEqual([one.get("key") for one in settled.get("settled") or ()],
                         [key], settled)
        self.assertFalse((settled.get("settled") or [{}])[0].get("sent"),
                         "the settle wrote a second page: %r" % (settled,))


if __name__ == "__main__":
    unittest.main()
