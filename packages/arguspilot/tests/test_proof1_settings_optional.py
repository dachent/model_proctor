#!/usr/bin/env python3
"""CFG-2#5 on the real tick: a setting the project states as not wanted is reported
with the state the platform shows, never as the harness enforcing it -- and the
project runs.

The audit (recut rc-1) found the observed state and the preference label each
asserted, and the governor blocking dispatch for the optional setting left the
named test green: the preflight was read, the tick was not. So the node is one
tick of the shipped governor: the project's config states `head_up_to_date` as
not wanted, the code host shows it present, and the tick must read it, name it
beside that state, and start the work.

Red when an optional setting stops a start, or when the record calls the
project's preference the harness's own enforcement.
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

import interfaces as ifc  # noqa: E402

OPTIONAL = "head_up_to_date"
NOTE = "the project's stated preference"


class Optional(GovCase):
    """One optional setting, one tick, one recorded reading."""

    def project(self):
        body = json.loads(json.dumps(gov_kit.PROJECT))
        body["settings"] = {"release_refs": [], "not_wanted": [OPTIONAL]}
        return body

    def governor_with(self, state="present", value="true"):
        governor = self.governor(project=self.project())
        presented = governor._raw_code_host.read_settings

        def read_settings(ref):
            views = list(presented(ref))
            views.append(ifc.SettingView(OPTIONAL, state, value))
            return views

        governor._raw_code_host.read_settings = read_settings
        return governor

    def recorded(self, governor):
        """The reading the tick recorded: the store's own newest settings event."""
        conn = governor.store().connection()
        row = conn.execute(
            "SELECT payload FROM events WHERE entity_type='settings_preflight' "
            "ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "no settings reading was recorded")
        return json.loads(row["payload"])

    def test_the_project_runs_and_the_setting_is_named_beside_its_state(self):
        """Red: a setting the project does not want stops the work it does want."""
        governor = self.governor_with()
        report = self.tick(governor)
        settings = report.dispatch["settings"]
        self.assertEqual(settings["state"], "ok", settings)
        self.assertEqual(settings["optional"], [OPTIONAL], settings)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        body = self.recorded(governor)
        self.assertEqual(body.get("ok"), True, body)
        self.assertEqual(body.get("refused"), [], body)
        rows = [one for one in body.get("optional") or ()
                if one.get("setting") == OPTIONAL]
        self.assertEqual(len(rows), 1, body.get("optional"))
        self.assertEqual(rows[0].get("preference"), "not wanted", rows[0])
        self.assertEqual(rows[0].get("observed"), "present", rows[0])
        self.assertIn(NOTE, rows[0].get("note") or "", rows[0])
        self.assertNotIn("enforced", (rows[0].get("note") or "").lower(), rows[0])

    def test_an_optional_setting_the_platform_cannot_show_still_lets_it_run(self):
        """Red: an optional setting read as UNKNOWN refuses the start it never owned."""
        governor = self.governor_with(state="unknown", value="")
        report = self.tick(governor)
        settings = report.dispatch["settings"]
        self.assertEqual(settings["state"], "ok", settings)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        rows = [one for one in self.recorded(governor).get("optional") or ()
                if one.get("setting") == OPTIONAL]
        self.assertEqual(rows[0].get("observed"), "unknown", rows[0])
        self.assertEqual(rows[0].get("preference"), "not wanted", rows[0])


if __name__ == "__main__":
    unittest.main()
