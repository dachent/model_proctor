#!/usr/bin/env python3
"""One remote write by one process, for the kill tests beside it (r17/LED-4#9).

The test arms the file-backed host with a delay, spawns this process and kills it
while the write's answer is held: the object is on the platform and the intent is
open. Nothing here decides anything -- it makes the write the shipped path makes:

  python ledger_child.py withdraw <db> <code-host.json> <number> <head>
  python ledger_child.py findings <db> <code-host.json> <number> <head>
"""
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_PKG))
for _path in (os.path.join(_REPO, "core"), _PKG, os.path.join(_PKG, "bar"),
              _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import approval  # noqa: E402
import hosts  # noqa: E402
import lease_store  # noqa: E402
import outbound_gate  # noqa: E402
import platform_double  # noqa: E402
import refusal  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
LANE = "s3f-kill"


def main(argv):
    mode, db, code_path, number, head = argv[1:6]
    dialect = argv[6] if len(argv) > 6 else "github"
    number = int(number)
    conn = state_schema.open_control(db, create=False)
    gate = outbound_gate.OutboundGate(conn=conn, lane=LANE, policy=POLICY)
    leases = lease_store.LeaseStore(db)
    writer = remote_writes.RemoteWriter(
        db, lane=LANE, policy=POLICY, repo=platform_double.REPO, gate=gate,
        settle_seconds=30, clock=time.time, sleep=lambda seconds: None,
        lease_store=leases)
    if dialect == "bitbucket":
        # the platform's own shapes: a withdrawal here is a build status, and a
        # list too long for one is a commit comment -- a GitHub check is neither
        raw = hosts.BitbucketHost(
            platform_double.bitbucket_in_file(code_path),
            platform_double.REPO)
    else:
        raw = hosts.GitHubHost(platform_double.github_in_file(code_path),
                               platform_double.REPO,
                               principal=platform_double.APP)
    host = gate.gated_code_host(raw)
    if mode == "withdraw":
        answer = approval.revoke(
            host, number, head,
            reason=refusal.make("base_moved", number, "the kill test"),
            writer=writer, settle=60)
    else:
        answer = approval.post_findings(host, raw.pr_state(number),
                                        ["one open finding, no failing test"],
                                        writer=writer, settle=60)
    print(answer.state)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
