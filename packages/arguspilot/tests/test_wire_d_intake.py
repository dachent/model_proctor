#!/usr/bin/env python3
"""WIRE-D item 4: `check_intake`'s two bad cases, fed to the newer reads.

`check_intake` (dispatch_gate) wants a full-ticket intake record and a live
change detection. The harness's newer read of the same two cases is the board
scan: `core/readiness.py:343 scan` reads the board twice and refuses a board
that moved, and the project's own key shape is `core/project_config.py`'s.

  * a ticket changed between the plan and the dispatch: the adapter answers a
    different state on the second board read, and `scan` answers `board_moving`
    (stopped — no dispatch is judged off a board that did not settle);
  * a ticket of another project: **a finding, not a fix**. `tracker.project`
    names the project ("DEMO") and `selection.keys` must be a key of it, but
    `project_config._selection` checks only the *kind's* shape
    (`key_ok(kind, key)`), so "Z-9" — another project's ticket — validates.
    The test asserts today's answer and says what to do when it is repaired.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_d_intake.py" -v
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "bar", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import jira_adapter as ja  # noqa: E402
import project_config  # noqa: E402
import readiness  # noqa: E402


def config(**over):
    body = {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-demo",
        "tracker": {"kind": "jira", "url": "https://tracker.invalid",
                    "project": "DEMO",
                    "statuses": {"workable": ["TODO", "CODING"],
                                 "done": ["DONE"],
                                 "held": ["BLOCKED"]}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["DEMO-1"]},
        "plan_home": {"kind": "comment"},
        "verification": {"trusted_commands": [["make"]]},
        "settings": {"release_refs": ["refs/heads/release/*"]},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
    }
    for path, value in over.items():
        target = body
        parts = path.split(".")
        for step in parts[:-1]:
            target = target[step]
        target[parts[-1]] = value
    return body


class MovingTicket(unittest.TestCase):
    """A ticket changed between the plan and the dispatch."""

    def setUp(self):
        self.saved = os.environ.get(ja.selftest_gate.ENV)
        os.environ[ja.selftest_gate.ENV] = ja.selftest_token()
        self.addCleanup(self.restore)

    def restore(self):
        if self.saved is None:
            os.environ.pop(ja.selftest_gate.ENV, None)
        else:
            os.environ[ja.selftest_gate.ENV] = self.saved

    def test_a_ticket_changed_between_two_reads_is_board_moving(self):
        scene = {"tickets": {"DEMO-1": {"key": "DEMO-1", "state": "TODO",
                                        "summary": "a change", "revision": 1}}}
        transport = ja.SceneTransport(scene)
        adapter = ja.JiraTrackerAdapter(transport=transport)
        original = adapter.list_ready
        state = {"reads": 0}

        def moving(query):
            rows = original(query)
            if not rows:
                # each board read has ended on its empty last page: the ticket
                # is not standing still, so no two reads can agree
                scene["tickets"]["DEMO-1"]["state"] = (
                    "BLOCKED" if scene["tickets"]["DEMO-1"]["state"] == "TODO"
                    else "TODO")
            return rows
        adapter.list_ready = moving
        read = readiness.scan(adapter, project_config.validate(config()))
        self.assertTrue(read.faults, "a board that moved is a named fault")
        self.assertEqual(read.faults[0]["reason"], readiness.BOARD_MOVING)


class ForeignKey(unittest.TestCase):
    """A ticket of another project, selected.

    FINDING: `core/project_config.py` `_selection` (the `key_ok(kind, key)`
    loop) checks the tracker kind's shape and never `tracker.project`, so
    another project's key validates. When the check learns the project prefix
    this test flips: invert it to assert `refused`.
    """

    def test_a_foreign_key_validates_today(self):
        document = config(**{"selection.keys": ["Z-9"]})
        try:
            taken = project_config.validate(document)
        except Exception as exc:                   # noqa: BLE001 - the repair
            self.fail("a foreign key is now refused (%s): invert this test "
                      "and retire the finding in docs/steps/S5.md"
                      % (exc,))
        self.assertEqual(list(taken["selection"]["keys"]), ["Z-9"],
                         "today the project prefix is not checked: "
                         "core/project_config.py _selection, key_ok(kind, key)")
        self.assertEqual(taken["tracker"]["project"], "DEMO")


if __name__ == "__main__":
    unittest.main()
