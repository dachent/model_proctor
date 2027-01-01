#!/usr/bin/env python3
"""LED-2#6 at the real tick: every kind the governor can hold is settled.

The reader's objection was that the pinned tick node seeds four named kinds and
this lane's per-kind node called `reconcile` itself. Here the governor's own
tick (`gov/wiring.settle_writes`) is the settle: seven more kinds are left open
on the governor's own adapters (the object on the platform, the answer never
read), and successive ticks must look each up on its side and confirm it, a
bound of four per tick.

`custody_export` is not here: its object stands in the custody store, and the
governor's own wiring holds no custody adapter to write or find it (named in the
report).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_settle_kinds.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import remote_writes  # noqa: E402
import test_gov_settle as settle_fixture  # noqa: E402
#: `KindsSettle`'s own base is the bare name `GovCase`, and count_tests resolves
#: an ancestor's base in the module of the class it reads; bind it here.
from gov_kit import GovCase  # noqa: E402,F401

TICKET = settle_fixture.TICKET


class MoreKinds(settle_fixture.KindsSettle):
    def test_the_other_kinds_are_settled_by_successive_ticks(self):
        governor = self.governor()
        writer = self.writer(governor)
        tracker, host = governor._raw_tracker, governor._raw_code_host
        head = gov_kit.adapter_doubles.HEAD_SHA
        base = gov_kit.adapter_doubles.BASE_REF
        lease = self.lease(governor)
        host.create_branch("proof3/pr2", head, "bvh:pre-pr2-proof3")
        host.create_branch("proof3/merge", head, "bvh:pre-merge-proof3")
        merge_number = host.open_pr("proof3/merge", base, "a change", "a body",
                                    "bvh:merge-pre:proof3")
        plan = ifc.PlanView(locator="comment:1", digest="d", version="v1")
        keys = {
            "prompt": self.leave_open(
                governor, writer, governor.tracker, "prompt",
                "bvh:prompt:" + "e" * 16, TICKET, "a prompt",
                lambda body, key: tracker.comment(TICKET, body, key), lease),
            "anchor_post": self.leave_open(
                governor, writer, governor.tracker, "anchor_post",
                "bvh:anchor-" + "f" * 16, TICKET, "an anchor",
                lambda body, key: tracker.comment(TICKET, body, key), lease),
            "page": self.leave_open(
                governor, writer, governor.tracker, "page",
                "bvh:page:" + "1" * 16, TICKET, "a page",
                lambda body, key: tracker.comment(TICKET, body, key), lease),
            "plan_publish": self.leave_open(
                governor, writer, governor.tracker, "plan_publish",
                "bvh:publish-" + "2" * 16, TICKET, "a plan",
                lambda body, key: tracker.publish_plan(TICKET, plan, "v1", key),
                lease),
            "push": self.leave_open(
                governor, writer, governor.code_host, "push",
                "bvh:push:proof3/push", "proof3/push", "a branch",
                lambda body, key: host.create_branch("proof3/push", head, key),
                lease),
            "pr_open": self.leave_open(
                governor, writer, governor.code_host, "pr_open",
                "bvh:pr-open:" + "3" * 16, "the pr", "a pr",
                lambda body, key: host.open_pr("proof3/pr2", base, "a title",
                                               body, key), lease),
            "pr_merge": self.leave_open(
                governor, writer, governor.code_host, "pr_merge",
                "bvh:merge:" + "4" * 16, str(merge_number), "a merge",
                lambda body, key: host.merge(
                    merge_number, host.pr_state(merge_number).head_sha,
                    host.pr_state(merge_number).base_sha, body, key), lease),
        }
        settled = {}
        for _attempt in range(3):
            body = (self.tick(governor).dispatch or {}).get("settled_writes") or {}
            for one in body.get("settled") or ():
                settled[one.get("key")] = one
        for kind, key in keys.items():
            with self.subTest(kind=kind):
                self.assertIn(key, settled, (kind, sorted(settled)))
                self.assertEqual(settled[key].get("state"), "CONFIRMED",
                                 (kind, settled[key]))
                self.assertEqual(settled[key].get("outcome"), "LANDED",
                                 (kind, settled[key]))
                self.assertFalse(settled[key].get("sent"),
                                 (kind, "the settle wrote again"))
                self.assertEqual(self.state_of(key), "CONFIRMED", kind)


if __name__ == "__main__":
    unittest.main()
