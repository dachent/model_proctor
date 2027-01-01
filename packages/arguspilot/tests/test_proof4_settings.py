#!/usr/bin/env python3
"""MRG-4#4: one failed read does not stop dispatch; the first good read starts it.

R24 (plan row MRG-4): "a read that fails is tried 3 times within a minute before
the setting counts as UNKNOWN, and then once a minute, so dispatch comes back
with the first good read". Two nodes, both on the real `Governor.run_tick`:

  * **one** failed read inside the tick: the same tick reads again, the second
    try answers, and the target starts -- the tick reports `tries == 2` for that
    ref, so the retry is the reading's and not a second tick's;
  * **an outage**: the tick tries three times and refuses; after the minute's
    retry bound, the next tick's first good read starts the target on **one**
    try.

The failing read is the doubled host's own `read_settings` raising the refusal
the adapter answers with; nothing else is stubbed.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_settings.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402


def set_on_wiring(case, name, value):
    """Set one `gov/wiring.py` constant on every module object the tick may use."""
    import gov.wiring as as_package
    import wiring as as_flat
    modules = {as_package, as_flat} | {
        one for key, one in list(sys.modules.items())
        if key.endswith("wiring") and one is not None}
    for module in modules:
        case.addCleanup(setattr, module, name, getattr(module, name, None))
        setattr(module, name, value)
    return value


class Retried(GovCase):
    """The reading's own retries, seen in the tick's report."""

    def failing(self, times, ref="main"):
        """A host whose `read_settings` refuses `times` times for one ref."""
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

    def test_one_failed_read_does_not_stop_dispatch(self):
        governor, left = self.failing(1)
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(report.dispatch["settings"]["state"], "ok",
                         report.dispatch["settings"])
        self.assertEqual(report.dispatch["settings"]["tries"].get("main"), 2,
                         report.dispatch["settings"].get("tries"))
        self.assertEqual(left["n"], 0, "the second try was the good read")

    def test_the_first_good_read_after_an_outage_starts_on_one_try(self):
        set_on_wiring(self, "SETTINGS_RETRY_S", 0)   # the minute has passed
        governor, left = self.failing(99)
        self.assertEqual(self.tick(governor).dispatch["started"], [],
                         "three refused tries stop this tick's dispatch")
        left["n"] = 0                                # the host answers again
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(report.dispatch["settings"]["state"], "ok",
                         report.dispatch["settings"])
        self.assertEqual(report.dispatch["settings"]["tries"].get("main"), 1,
                         report.dispatch["settings"].get("tries"))


if __name__ == "__main__":
    unittest.main()
