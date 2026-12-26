#!/usr/bin/env python3
"""An approval cannot be confirmed on either real host (product fault, S5/WIRE-D).

What the code says, read on this head:

* `core/remote_writes.py:KIND_TABLE` says the `Found` a key answers for an
  `approval` write is `kind == "approval"`, on a tracker and on a code host;
* `bar/hosts.py`'s two real adapters — `GitHubHost.lookup_by_key` and
  `BitbucketHost.lookup_by_key` — answer the search hit: the issue or pull
  request whose text carries the key, `kind` `"pull"` or `"issue"`, and no
  `body_hash`.

`RemoteWriter.look_at` refuses a kind that is not in the table, and `settle`
turns that into doubt: every approval written through either real host ends
`OUTCOME_UNKNOWN`, and the bar's approval of a green PR can never be confirmed.

This test shows it over a recorded transport (no network): the host's own
`lookup_by_key` answers `"pull"`, and the shipped writer's send settles in doubt
for that reason. It is written for S5's lane (WIRE-D): when the hosts or the
table are fixed, this test flips — `lookup_by_key` will answer an approval (or
the table will accept a pull), the send will confirm, and the assertion below
says what to do then.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_bar_approval_settle.py" -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG,
              _PKG / "bar", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402
import hosts  # noqa: E402

HEAD = "a" * 40
NUMBER = 7
KEY = "bvh:bar-approve:%d:%s" % (NUMBER, HEAD)


class Answer:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    def header(self, name):
        return None


class Recorded:
    """A transport that answers the recorded replies and nothing else."""

    def __init__(self, replies):
        self.replies = dict(replies)
        self.calls = []

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url))
        for (want_method, want), answer in self.replies.items():
            if want_method == method and want in url:
                return Answer(200, json.dumps(answer).encode("utf-8"))
        return Answer(404, b"{}")


def recorded_replies():
    search = {"items": [{"number": NUMBER,
                         "title": "step/%d" % NUMBER,
                         "body": "the key %s rides here" % KEY,
                         "pull_request": {"url": "x"}}]}
    check = {"id": 9, "state": "success"}
    return {("GET", "/search/issues"): search,
            ("POST", "/check-runs"): check}


class TheApprovalSettle(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bar-approve-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "control.db"
        conn = state_schema.open_control(self.db, create=True)
        state_schema.set_incidents_source(conn, "control.db")
        conn.close()

    def test_the_table_expects_an_approval_kind(self):
        tracker, host, _listing = remote_writes.KIND_TABLE["approval"]
        self.assertEqual(host, ("approval",))
        self.assertEqual(tracker, ("approval",))

    def test_a_real_host_answers_a_pull_for_the_key(self):
        transport = Recorded(recorded_replies())
        host = hosts.GitHubHost(transport, "example/mission")
        found = host.lookup_by_key(KEY)
        self.assertEqual(found.kind, "pull", found)
        self.assertIsNone(found.body_hash, found)

    def test_the_writers_send_settles_in_doubt_for_the_kind(self):
        transport = Recorded(recorded_replies())
        host = hosts.GitHubHost(transport, "example/mission")
        conn = state_schema.open_control(self.db, create=False)
        self.addCleanup(conn.close)
        policy = {"scan": "secret-engine/v1", "fail_closed": True}
        gate = outbound_gate.OutboundGate(conn=conn, lane="bar-probe",
                                          policy=policy)
        import lease_store
        writer = remote_writes.RemoteWriter(
            self.db, lane="bar-probe", policy=policy, repo="example/mission",
            gate=gate, settle_seconds=30, sleep=lambda _seconds: None,
            lease_store=lease_store.LeaseStore(self.db))
        gated = gate.gated_code_host(host)
        outcome = writer.send(
            gated, lambda watched, key: watched.approve(NUMBER, HEAD, key),
            kind="approval", target=str(NUMBER), body="", key=KEY,
            ttl_seconds=1)
        result = outcome.result
        outcome_state = str(getattr(result, "outcome", "") or "")
        self.assertEqual(
            outcome_state, "OUTCOME_UNKNOWN",
            "if this now confirms, S5/WIRE-D fixed the approval settle: invert "
            "this test (a real host's approval must confirm) and retire the "
            "doubt reason below: %r" % (getattr(outcome, "why", None),))
        why = str(getattr(outcome, "why", "") or "").lower()
        self.assertIn("approval", why,
                      "the doubt must name the kind mismatch, not something "
                      "else: %r" % (why,))


if __name__ == "__main__":
    unittest.main()
