#!/usr/bin/env python3
"""S4-O47 AK-4: the ticket of a branch is the lane's ticket, and one path spelling
reaches the trailing-dot and trailing-space forms.

The review's AK-4 on `step/S4-O35` (W-2's residual):

  (a) a lane on `step/1` (`DEMO-1`) could hijack another ticket's wider scope
      (`DEMO-2`) by naming `"DEMO-2"` in its commit text -- `bar_hook._scope`
      resolved the texts' ticket **before** the branch's lane ticket;
  (b) the Windows spellings `"foo.pth "` and `"conftest.py."` passed the
      protected-path check and were approved under `SCOPE DEMO-1: **`.

The lead's rules: the ticket of a branch is the lane's ticket, and text in a
commit or a pull request never overrides it; a path has one spelling, the
trailing dots and spaces included.

Run: python -m unittest test_s4_o47_scope_ticket_paths -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_bar_b  # noqa: E402
import test_s4_o35_scope_paths as kit  # noqa: E402


class Base(kit.Base):
    """The W-2 bed: the shipped bar over the real store, two lanes and two tickets."""

    LANES = [
        {"key": "t-1", "lane": "1", "repo": "example/repo",
         "tracker_ticket": "DEMO-1", "base_ref": "integration/s2",
         "data_policy": {"scan": "secret-engine/v1", "fail_closed": True}},
        {"key": "t-2", "lane": "2", "repo": "example/repo",
         "tracker_ticket": "DEMO-2", "base_ref": "integration/s2",
         "data_policy": {"scan": "secret-engine/v1", "fail_closed": True}},
    ]

    def two_rulings(self):
        self.ruling("SCOPE DEMO-1: docs/**", source="github:comment:12",
                    ruling_id="R-scope-1")
        self.ruling("SCOPE DEMO-2: src/**", source="github:comment:13",
                    ruling_id="R-scope-2")

    def host(self, changed, *, ticket_word=None, number=1):
        host = test_bar_b.PipelineHost(
            [test_bar_b.real.Pr(number, test_bar_b.HEAD)],
            {test_bar_b.HEAD: (test_bar_b.a_green_run(),)},
            settings={"integration/s2": test_bar_b.SPRINT_SETTINGS,
                      "main": test_bar_b.MAIN_SETTINGS})
        host.trees[test_bar_b.HEAD] = "tree-head"
        host.changed = tuple(changed)
        message = "a change\nTier: T1\nData: repo_code\nUndo: <=2"
        if ticket_word:
            message += "\n\n" + ticket_word
        host.check["message"] = message
        return host

    def judge(self, host, number=1, **over):
        return self.answer(self.tick(
            host, project=self.project(("DEMO-1", "DEMO-2")),
            targets=self.LANES, **over), number)


class LaneTicket(Base):
    """AK-4(a): the branch's lane decides, never the texts."""

    def test_a_lane_cannot_hijack_another_tickets_scope_by_naming_it_in_text(self):
        self.two_rulings()
        self.bed.receipt("tree-head")
        host = self.host(("src/hijacked.py",), ticket_word="DEMO-2", number=1)
        one = self.judge(host)
        self.assertIn("scope_outside", one["codes"], one)
        self.assertFalse(one["approved"], one)
        self.assertEqual(one["scope"]["subject"], "DEMO-1", one)
        self.assertEqual(host.writes, [], one)

    def test_a_lane_naming_another_ticket_beside_its_own_is_not_narrowed(self):
        self.two_rulings()
        self.bed.receipt("tree-head")
        host = self.host(("src/ok.py",),
                         ticket_word="depends on DEMO-1; DEMO-2", number=2)
        one = self.judge(host, number=2)
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["scope"]["ticket"], "DEMO-2", one)


class PathSpelling(Base):
    """AK-4(b): the trailing space and the trailing dot are the same file."""

    def test_a_trailing_space_or_dot_does_not_reach_a_protected_file(self):
        self.ruling("SCOPE DEMO-1: **")
        for changed in ("foo.pth ", "foo.pth.", "conftest.py.", "conftest.py "):
            with self.subTest(changed=changed):
                self.bed.receipt("tree-head")
                host = self.host((changed,), ticket_word="DEMO-1", number=1)
                one = self.judge(host)
                self.assertIn("scope_outside", one["codes"], (changed, one))
                self.assertFalse(one["approved"], (changed, one))
                self.assertEqual(host.writes, [], (changed, one))


if __name__ == "__main__":
    unittest.main()
