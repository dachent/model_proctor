#!/usr/bin/env python3
"""The mission's page-settle flake, at the one place it turns on (S3-O64).

`lanes/s1/mission-flake.txt`: a page written by a killed tick stayed WRITTEN, its
last result OUTCOME_UNKNOWN. Four ticks inside the lease named it `lease_held`;
two ticks whose clock was moved **past the lease's own end** (`clock_offset_s`
57.3 on a lease ending at 09:12:43Z) returned 0 and settled nothing. Past its end
the lease is refused, so the sweep never reaches the lookup that would confirm
the page — the page stays in doubt although nothing of the attempt is alive.

The arithmetic is not the cause: `state_page_settle` computes the offset from
the lease's own `ends_at` and adds two seconds, and the child's clock starts
after that; every printout of the flake shows the after-ticks *past* the end.
What decides is the store's liveness answer for the recorded process. On a busy
runner the killed tick's pid is reused, and `_running` answers `None` for a pid
it may not open (access denied) — the honest answer is "not observable". The
writer then passes `dead_owner=False` (the lease has ended; `holding`'s own
comment: "past its end the ordinary rule applies — the expiry is the evidence")
and the store still demands that every recorded process read **dead**:
`_refuse_living` raises `lease_child_unreadable`, the writer names it
`lease_held`, and the lease holds the repo for ever.

This file pins the two sides of that rule. The first test is the flake's shape
and is RED on this tree; the second is the rule that must survive any repair (a
proven living owner holds the repo whatever its end time says).
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402

PUBLIC = "example/repo"
LANE = "s3/o64"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}


def _iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


class _World:
    """One store, one remote-write lease taken by "a killed tick", one clock."""

    def __init__(self, test):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-o64-lease-"))
        self.conn = schema.open_control(self.directory / "control.db", create=True)
        schema.set_incidents_source(self.conn, "control.db")
        self.conn.commit()
        self.now = time.time()
        self.store = leases_module.LeaseStore(
            self.directory / "control.db", clock=lambda: _iso(self.now))
        ident = ifc.ProcessIdentity.current()
        self.lease = self.store.acquire_remote_write(PUBLIC, "killed/1/x",
                                                    [ident], 60)
        test.addCleanup(self.close)

    def past_the_end(self, seconds=61):
        """The clock moved past the lease's own end: no waiting, no retry."""
        self.now += seconds
        return self.now

    def writer(self):
        return remote_writes.RemoteWriter(
            self.directory / "control.db", lane=LANE, policy=POLICY,
            repo=PUBLIC, settle_seconds=120, clock=lambda: self.now,
            lease_store=self.store)

    def close(self):
        try:
            self.conn.close()
        except Exception:                      # noqa: BLE001 - closing anyway
            pass
        import shutil
        shutil.rmtree(str(self.directory), ignore_errors=True)


class TheLeasePastItsEnd(unittest.TestCase):
    """`holding()` on a lease whose own end has passed."""

    def answer(self, value):
        """The platform's answer to "can this pid be observed?".

        `_running` is the one call that asks it (`OpenProcess` +
        `WaitForSingleObject`); a pid a caller may not open — a reused number on
        a busy runner — is `None`, "not observable", never "no such process".
        """
        saved = leases_module._running
        leases_module._running = lambda pid: value
        self.addCleanup(setattr, leases_module, "_running", saved)

    def test_an_unobservable_owner_past_the_end_does_not_hold_the_repo(self):
        world = _World(self)
        world.past_the_end()
        self.answer(None)
        writer = world.writer()
        self.addCleanup(writer.close)
        try:
            with writer.holding() as lease:
                taken = lease
        except remote_writes.RemoteWriteRefused as exc:
            self.fail(
                "past its own end the expiry is the evidence: the lease %s "
                "ended and its owner cannot be observed, so a tick may take the "
                "repo and settle the page. The writer refused: %s (%s)"
                % (world.lease.lease_id, exc.code, exc.detail))
        self.assertFalse(taken is None)

    def test_a_living_owner_past_the_end_still_holds_the_repo(self):
        """The rule a repair may not drop: a shown living owner holds it."""
        world = _World(self)
        world.past_the_end()
        self.answer(True)
        writer = world.writer()
        self.addCleanup(writer.close)
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            with writer.holding():
                self.fail("a living owner's lease was taken")
        self.assertEqual(caught.exception.code, ifc.LEASE_HELD)


if __name__ == "__main__":
    unittest.main()
