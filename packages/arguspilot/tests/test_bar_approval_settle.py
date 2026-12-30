#!/usr/bin/env python3
"""An approval on a real host confirms: taken over from the mission lane, inverted.

The mission lane's `test_bar_approval_settle.py` showed the fault: `KIND_TABLE`
expects a `Found` of kind `approval`, and both real adapters answered the search
hit (`pull`/`issue`), so every approval written through a real host ended
`OUTCOME_UNKNOWN`. Its message says what to do when the hosts are fixed: invert
the test and retire the doubt reason.

The repair (`hosts.lookup_by_key`): GitHub reads the App's own check at the head
(`governor-bar`, the key in its summary, the latest of them deciding — a revoke
posts the same name as `failure`), Bitbucket reads the PR's approvals by our
identity (`/user`). Here both are driven over recorded, stateful transports and
the shipped `RemoteWriter` must end `LANDED`/`CONFIRMED`; a revoked approval and
one of another head must end in doubt, on both.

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

import approval  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402
import hosts  # noqa: E402

HEAD = "a" * 40
OTHER = "b" * 40
NUMBER = 7
KEY = "bvh:bar-approve:%d:%s" % (NUMBER, HEAD)
APP = "svc-bvh-gov"
ACCOUNT = "acc-1"


class Answer:
    def __init__(self, status, body=None):
        self.status = status
        self.body = json.dumps(body if body is not None else {}).encode("utf-8")

    def header(self, name):
        return None


class Github:
    """A recorded GitHub: the PR, its comments, and the App's check runs."""

    def __init__(self, app_slug=APP, no_time=False):
        self.app = app_slug
        self.no_time = no_time
        self.checks = []
        self.calls = []

    def calls_of(self, method, suffix):
        return [one for one in self.calls
                if one[0] == method and one[1].endswith(suffix)]

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url))
        body = json.loads(payload) if payload else {}
        if url.endswith("/check-runs") and method == "POST":
            run = {"id": len(self.checks) + 1, "name": body.get("name"),
                   "head_sha": body.get("head_sha"),
                   "status": "completed", "conclusion": body.get("conclusion"),
                   "output": body.get("output") or {},
                   "app": ({"slug": self.app} if self.app else {})}
            if not self.no_time:
                run["started_at"] = "2026-12-24T10:00:0%dZ" % (
                    len(self.checks) + 1)
            self.checks.append(run)
            return Answer(201, run)
        if "/commits/%s/check-runs" % HEAD in url:
            return Answer(200, {"total_count": len(self.checks),
                                "check_runs": list(self.checks)})
        if "/commits/" in url and "/check-runs" in url:
            return Answer(200, {"total_count": 0, "check_runs": []})
        if "/issues/%d/comments" % NUMBER in url:
            return Answer(200, [])
        if "/pulls/%d/reviews" % NUMBER in url:
            return Answer(200, [])
        if url.endswith("/pulls/%d" % NUMBER) and method == "GET":
            return Answer(200, {"number": NUMBER, "state": "open",
                                "mergeable": True,
                                "head": {"ref": "step/1", "sha": HEAD},
                                "base": {"ref": "integration/s2",
                                         "sha": OTHER},
                                "user": {"id": 9, "login": "agent-bot"},
                                "merge_commit_sha": None})
        if "/search/issues" in url:
            return Answer(200, {"items": []})
        return Answer(404)


class Bitbucket:
    """A recorded Bitbucket: the PR's participants, and who this host is."""

    def __init__(self, mine=ACCOUNT, participant=None):
        self.mine = mine
        self.participant = participant or mine
        self.approved = False
        self.calls = []

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url))
        if url.endswith("/user"):
            return Answer(200, {"uuid": "{me}", "account_id": self.mine,
                                "nickname": "gov"})
        if url.endswith("/pullrequests/%d/approve" % NUMBER) and method == "POST":
            self.approved = True
            return Answer(200, {})
        if url.endswith("/pullrequests/%d/approve" % NUMBER) and method == "DELETE":
            self.approved = False
            return Answer(204, {})
        if url.endswith("/pullrequests/%d" % NUMBER):
            participants = ([{"user": {"account_id": self.participant},
                              "approved": True}] if self.approved else [])
            return Answer(200, {
                "id": NUMBER, "state": "OPEN",
                "author": {"account_id": "acc-author"},
                "source": {"branch": {"name": "step/1"},
                           "commit": {"hash": HEAD}},
                "destination": {"branch": {"name": "integration/s2"},
                                "commit": {"hash": OTHER}},
                "participants": participants})
        if url.endswith("/pullrequests/%d/merge" % NUMBER):
            return Answer(200, {"mergeable": True})
        if "/commit/%s/statuses" % HEAD in url:
            return Answer(200, {"values": []})
        return Answer(404)


class TheApprovalSettle(unittest.TestCase):

    class Writer:
        """A writer that performs the call and reports it landed."""

        def send(self, host, call, **kwargs):
            call(host, kwargs["key"])
            result = type("R", (), {"outcome": "LANDED"})()
            return type("D", (), {"result": result, "state": "LANDED"})()

    def read(self, host):
        view = host.pr_state(NUMBER)
        return type("Read", (), {"pr": view})()

    def verdict(self):
        return type("Verdict", (), {"approved": True, "reasons": ()})()
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bar-approve-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "control.db"
        conn = state_schema.open_control(self.db, create=True)
        state_schema.set_incidents_source(conn, "control.db")
        conn.close()

    def send(self, host, head=HEAD, key=KEY):
        conn = state_schema.open_control(self.db, create=False)
        self.addCleanup(conn.close)
        policy = {"scan": "secret-engine/v1", "fail_closed": True}
        gate = outbound_gate.OutboundGate(conn=conn, lane="bar-probe",
                                          policy=policy)
        writer = remote_writes.RemoteWriter(
            self.db, lane="bar-probe", policy=policy, repo="example/mission",
            gate=gate, settle_seconds=30, sleep=lambda _seconds: None,
            lease_store=lease_store.LeaseStore(self.db))
        gated = gate.gated_code_host(host)
        return writer.send(
            gated, lambda watched, intent_key: watched.approve(NUMBER, head,
                                                               intent_key),
            kind="approval", target=str(NUMBER),
            body=approval.fact(NUMBER, head, approval.APPROVED), key=key,
            ttl_seconds=60)

    def state(self, outcome):
        result = outcome.result
        return str(getattr(result, "outcome", "") or "")

    # -- the governor's own check is the approval the read-back sees --------
    def test_github_our_check_is_an_approval_at_that_head(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        view = host.pr_state(NUMBER)
        self.assertIn("gh-app:%s" % APP, view.approvals, view.approvals)
        found = host.lookup_by_key(KEY)
        self.assertEqual(found.kind, "approval")

    def test_github_a_revoke_ends_our_approval(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        host.revoke_approval(NUMBER, KEY)
        self.assertNotIn("gh-app:%s" % APP, host.pr_state(NUMBER).approvals)

    def test_github_our_approval_at_another_head_is_not_this_head(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        self.assertNotIn("gh-app:%s" % APP, host.approvals_at(NUMBER, OTHER))

    def test_github_another_apps_check_is_not_ours(self):
        transport = Github(app_slug="someone-else")
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        self.assertNotIn("gh-app:%s" % APP, host.pr_state(NUMBER).approvals)

    def test_a_github_approve_one_settles_on_the_checks_surface(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        one = approval.approve_one(host, self.read(host), self.verdict(),
                                   writer=self.Writer(), account="gh-app:%s" % APP)
        self.assertEqual(one.state, "approved", one.as_dict())

    def test_github_our_check_read_failure_is_unknown_not_absent(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        # the next read of the checks fails: unread is not "no approval"
        def broken(method, url, headers, payload):
            if "/check-runs" in url:
                return Answer(500, {"message": "boom"})
            return transport(method, url, headers, payload)
        host.transport = broken
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.approvals_at(NUMBER, HEAD)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_github_a_run_without_a_time_cannot_be_latest(self):
        transport = Github(no_time=True)
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.approvals_at(NUMBER, HEAD)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_an_unreadable_check_leaves_approve_one_unknown_with_one_post(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        original = host.approve

        def approve_then_break(number, head, key):
            original(number, head, key)
            host.transport = lambda method, url, headers, payload: (
                Answer(500, {}) if "/check-runs" in url else
                transport(method, url, headers, payload))
        host.approve = approve_then_break
        one = approval.approve_one(host, self.read(host), self.verdict(),
                                   writer=self.Writer(), account="gh-app:%s" % APP)
        self.assertEqual(one.state, "unknown", one.as_dict())
        self.assertEqual(len(transport.calls_of("POST", "/check-runs")), 1)

    # -- GitHub: the approval is the App's check ---------------------------
    def test_a_github_approval_confirms(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        outcome = self.send(host)
        self.assertIn(self.state(outcome), ("LANDED", "CONFIRMED"),
                      getattr(outcome, "why", ""))

    def test_a_github_approval_of_another_app_is_not_ours(self):
        transport = Github(app_slug="someone-else")
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        outcome = self.send(host)
        self.assertEqual(self.state(outcome), "OUTCOME_UNKNOWN",
                         getattr(outcome, "why", ""))

    def test_a_github_host_without_an_app_identity_refuses(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.lookup_by_key(KEY)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_a_github_check_without_an_app_slug_is_not_ours(self):
        transport = Github(app_slug="")
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.lookup_by_key(KEY)
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)

    def test_a_github_approval_that_was_withdrawn_is_not_ours(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        host.revoke_approval(NUMBER, KEY)
        found = None
        try:
            found = host.lookup_by_key(KEY)
        except ifc.InterfaceRefused as exc:
            self.assertEqual(exc.code, ifc.KEY_LOOKUP_MISSING)
        self.assertIsNone(found, "a withdrawn verdict is not an approval")

    # -- the approval's own round trip: approve, revoke, lookup -------------
    def test_github_approve_revoke_lookup(self):
        transport = Github()
        host = hosts.GitHubHost(transport, "example/mission", principal=APP)
        host.approve(NUMBER, HEAD, KEY)
        found = host.lookup_by_key(KEY)
        self.assertEqual(found.kind, "approval")
        host.revoke_approval(NUMBER, KEY)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.lookup_by_key(KEY)
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)

    def test_bitbucket_approve_revoke_lookup(self):
        transport = Bitbucket()
        host = hosts.BitbucketHost(transport, "ws/mission")
        host.approve(NUMBER, HEAD, KEY)
        found = host.lookup_by_key(KEY)
        self.assertEqual(found.kind, "approval")
        host.revoke_approval(NUMBER, KEY)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.lookup_by_key(KEY)
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)

    # -- Bitbucket: the approval is the PR participant ---------------------
    def test_a_bitbucket_approval_confirms(self):
        transport = Bitbucket()
        host = hosts.BitbucketHost(transport, "ws/mission")
        outcome = self.send(host)
        self.assertIn(self.state(outcome), ("LANDED", "CONFIRMED"),
                      getattr(outcome, "why", ""))

    def test_a_bitbucket_approval_of_another_account_is_not_ours(self):
        transport = Bitbucket(mine=ACCOUNT, participant="someone-else")
        host = hosts.BitbucketHost(transport, "ws/mission")
        host.approve(NUMBER, HEAD, KEY)
        found = None
        try:
            found = host.lookup_by_key(KEY)
        except ifc.InterfaceRefused as exc:
            self.assertEqual(exc.code, ifc.KEY_LOOKUP_MISSING)
        self.assertIsNone(found, "another account's approval is not ours")


if __name__ == "__main__":
    unittest.main()
