#!/usr/bin/env python3
"""r20 (12): the tick's sweep takes the writer's own order, not a second sort.

`RemoteWriter.pending()` holds the intents that ended `NOT_FOUND` too (the
recovery's "may be written again"), and `RemoteWriter.sweep_order` puts them
*last* so they cannot crowd out the rest. `wiring.settle_writes` used to sort the
same rows again by `created_at` and take the first four: four old `NOT_FOUND`
rows then held every slot of every tick, and a newer killed write was never
settled. Here the store holds exactly that: four settled rows and one newer
intent whose check did land.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_settle_order.py" -v
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _PKG, _PKG / "bar", _PKG / "gov", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import wiring  # noqa: E402
from test_bar_approval_hosts import HEAD, World, approval  # noqa: E402


class _NullTracker:
    """A tracker with nothing to answer: this store holds no tracker intent."""

    def lookup_by_key(self, intent_key):
        raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING, intent_key)


class Order(unittest.TestCase):
    def governor(self, world):
        gate = world.gate.gated_code_host(world.host)
        return SimpleNamespace(writer=lambda: world.writer,
                               code_host=gate,
                               tracker=gate_tracker(world))

    def not_found(self, world, number):
        """One settled row: begun, claimed, and never found by the host."""
        key = approval.key_for(number, HEAD) + ":1"
        world.writer.begin(world.gated(), "approval", target=str(number),
                           body=approval.fact(number, HEAD, approval.APPROVED),
                           key=key)
        store = world.writer.intent_by_key(key)
        # the attempt's own holder is gone: a killed governor's lease
        dead = ifc.ProcessIdentity(pid=999999, created_at="134427200000000000")
        lease = world.leases.acquire_remote_write(
            "example/repo", "s3/n1/%d" % number, (dead,), 60)
        world.writer.claim(store, lease)
        blind = world.host.lookup_by_key

        def missing(intent_key):
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)

        world.host.lookup_by_key = missing
        world.conn.execute("UPDATE remote_write_results SET written_at=?",
                           ("2000-01-01T00:00:00Z",))
        world.conn.commit()
        world.writer.reconcile(world.gated(), keys=[key])
        world.host.lookup_by_key = blind
        return key

    def test_four_settled_rows_do_not_starve_a_newer_intent(self):
        world = World(self, "github")
        settled = [self.not_found(world, 10 + number) for number in range(4)]
        rows = [dict(one) for one in world.conn.execute(
            "SELECT i.key, r.outcome FROM remote_write_intents i JOIN "
            "remote_write_results r ON r.intent_id = i.intent_id "
            "ORDER BY i.rowid")]
        self.assertEqual([row["outcome"] for row in rows], ["NOT_FOUND"] * 4,
                         rows)
        # a newer killed write whose check did land
        original = world.kill_after("approve")
        with self.assertRaises(KeyboardInterrupt):
            world.approve()
        world.host.approve = original
        killed = [row for row in world.rows() if row["key"] not in settled]
        self.assertEqual(len(killed), 1, killed)
        body = wiring.settle_writes(self.governor(world))
        self.assertEqual(body.get("state"), "swept", body)
        row = [dict(one) for one in world.conn.execute(
            "SELECT i.key, i.state, r.outcome FROM remote_write_intents i "
            "LEFT JOIN remote_write_results r ON r.intent_id = i.intent_id "
            "WHERE i.key=?", (killed[0]["key"],))][0]
        self.assertEqual(row["state"], "CONFIRMED",
                         "the newer intent was starved: %s" % (body,))


def gate_tracker(world):
    return world.gate.gated_tracker(_NullTracker())


if __name__ == "__main__":
    unittest.main()
