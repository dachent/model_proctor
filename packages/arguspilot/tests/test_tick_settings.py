#!/usr/bin/env python3
"""CFG-2 at the tick: a refused settings verdict refuses the start (hole 4).

The module is covered elsewhere (`core/tests/test_settings_preflight.py`); what
nothing showed is the governor obeying its verdict. Here the verdict is not
handed to the dispatch: the kit's adapters answer the platform's words, one
mandatory setting is stated **absent**, and the tick itself computes the verdict
and refuses the target — naming the setting — so no session is made. Its twin,
every setting present, starts the lane on the same tick shape.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_tick_settings.py" -v
"""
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

TARGET = "t-1"
#: The settings a rightly configured repository states, as the platform answers
#: them: one view per name, the value in the platform's own words.
PRESENT = (("no_direct_push", "owner only"), ("owner_only_merge", "owner only"),
           ("pr_only", "required"), ("required_checks", "pinned-check\nsuites"),
           ("no_force_push", "refused"), ("no_deletion", "refused"),
           ("governor_approval", "1"), ("required_approvals", "1"))


def stating(missing=None, absent=()):
    """The host's read_settings answer with one name missing or stated absent."""
    def read_settings(ref):
        views = []
        for name, value in PRESENT:
            if name == missing:
                continue
            state = "absent" if name in absent else "present"
            views.append(ifc.SettingView(
                name, state, None if state == "absent" else value))
        return views
    return read_settings


class Refused(GovCase):
    def test_a_refused_verdict_refuses_the_start_and_names_the_setting(self):
        governor = self.governor()
        governor._raw_code_host.read_settings = stating(absent=("no_deletion",))
        report = self.tick(governor)
        refused = [one for one in report.dispatch.get("refused") or ()
                   if one.get("target") == TARGET]
        self.assertTrue(refused, report.dispatch)
        self.assertIn("no_deletion", str(refused[0]), refused)
        self.assertIn("absent", str(refused[0]), refused)
        self.assertEqual(report.dispatch.get("started"), [],
                         "a refused verdict started a lane")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM sessions").fetchone()[0], 0,
            "a refused verdict left a session")
        events = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='settings_preflight' "
            "ORDER BY seq").fetchall()
        self.assertTrue(events, "the tick recorded no verdict")
        verdict = str(events[-1][0])
        self.assertIn('"ok":false', verdict)
        self.assertIn('"setting":"no_deletion"', verdict)
        self.assertIn('"reason":"absent"', verdict)


class Stated(GovCase):
    def test_the_complete_twin_starts_the_lane(self):
        governor = self.governor()
        governor._raw_code_host.read_settings = stating()
        report = self.tick(governor)
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("target") == TARGET]
        self.assertTrue(started, report.dispatch)
        self.assertTrue(started[0].get("session_id"), started)
        self.assertGreaterEqual(self.conn.execute(
            "SELECT COUNT(*) FROM sessions").fetchone()[0], 1,
            "the start left no session row")
        events = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='settings_preflight' "
            "ORDER BY seq").fetchall()
        self.assertTrue(events, "the tick recorded no verdict")
        self.assertIn('"ok":true', str(events[-1][0]))


if __name__ == "__main__":
    unittest.main()
