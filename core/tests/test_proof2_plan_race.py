#!/usr/bin/env python3
"""PLN-3: a tracker edit between the read and the publish loses nothing.

The reviewer's rows (lanes/s1/recut-rc-2.md, PLN-3#2 and #3) said the pinned
publish fixtures started from an already-moved home: one read was compared with
a base the fixture also stated, so no edit ever landed between them. This node
takes the base from a real read, lets another harness publish land on the ticket
after it, and then publishes: the home has moved since the plan was made, the
publish is CONFLICT, the other writer's text stands untouched, and nothing of
this publish is recorded as current.

Run: python -m unittest test_proof2_plan_race -v
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT / "core", ROOT / "core" / "tests" / "fakes"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import plan_publish  # noqa: E402
import project_config  # noqa: E402
from fake_tracker import TICKET, FakeTracker  # noqa: E402

LANE = "s1/plan-race"
PLAN_A = ("## Implementation Plan\n"
          "Status: APPROVED\n"
          "1. Add the setting to the config.\n")
PLAN_B = ("## Implementation Plan\n"
          "Status: APPROVED\n"
          "1. Add the setting to the config.\n"
          "2. And the other lane's step.\n")
PLAN_C = ("## Implementation Plan\n"
          "Status: APPROVED\n"
          "1. A third text nobody may lose.\n")


def config():
    return project_config.validate({
        "schema": "bvh.project-config/v1",
        "project_id": "proj-proof2-race",
        "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                    "project": "PROJ",
                    "statuses": {"workable": ["CODING"], "done": ["DONE"],
                                 "held": []}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": [TICKET]},
        "plan_home": {"kind": "comment"},
        "verification": {"trusted_commands": [["make"]],
                         "verify_timeout_s": 600, "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "settings": {"release_refs": []},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                        "publish": {"surfaces": ["plan"], "targets": []}},
    })


class Race(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plan-race-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        store = ledger_module.Ledger.create(self.tmp / "control.db")
        store.create_ticket(store.connection(), TICKET, "A fixture ticket",
                            at="2026-12-24T00:00:00")
        incidents_migrate.import_no_source(
            store.connection(), None, actor="fixture-operator",
            source_id="owner-1", role=incidents.ROLE_OWNER,
            at="2026-12-24T00:00:00")
        store.close()
        self.store = ledger_module.Ledger.open(self.tmp / "control.db")
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.fake = FakeTracker()
        self.fake.plans.clear()
        self.config = config()

    def publish(self, body, base_version):
        return plan_publish.publish(
            self.fake, self.store, TICKET, body, self.config, lane=LANE,
            base_version=base_version, at="2026-12-24T02:00:00")

    def current_digests(self):
        return [row[0] for row in self.conn.execute(
            "SELECT json_extract(payload, '$.digest') FROM events WHERE "
            "entity_type='plan_current' AND entity_id=?", (TICKET,))]

    def test_a_plan_that_moves_between_the_read_and_the_publish_is_conflict(self):
        first = self.publish(PLAN_A, "")
        self.assertEqual(first.status, plan_publish.PUBLISHED, first.detail)
        made_on = plan_home.view(self.fake.read_plan(TICKET), call="read")
        self.assertEqual(made_on.digest, plan_home.digest_of(PLAN_A))
        # the other writer's publish lands after this caller's read and before
        # its write: the same ticket, one version on
        other = self.publish(PLAN_B, made_on.version)
        self.assertEqual(other.status, plan_publish.PUBLISHED, other.detail)
        moved = plan_home.view(self.fake.read_plan(TICKET), call="read")
        self.assertNotEqual(moved.version, made_on.version)
        ours = self.publish(PLAN_C, made_on.version)
        self.assertEqual(ours.status, plan_publish.CONFLICT, ours.detail)
        self.assertFalse(ours.published)
        self.assertFalse(ours.sent, "a moved home is read before any write")
        self.assertIn("moved", ours.detail)
        # no content is lost: the racing writer's text is still the home's
        self.assertEqual(plan_home.digest_of(self.fake.plans[TICKET].body),
                         plan_home.digest_of(PLAN_B))
        self.assertTrue(plan_home.same_text(self.fake.plans[TICKET].body,
                                           PLAN_B), PLAN_B)
        # and no false publish: nothing of this text is recorded as current
        self.assertNotIn(plan_home.digest_of(PLAN_C), self.current_digests())
        self.assertEqual(self.current_digests()[-1],
                         plan_home.digest_of(PLAN_B))


if __name__ == "__main__":
    unittest.main()
