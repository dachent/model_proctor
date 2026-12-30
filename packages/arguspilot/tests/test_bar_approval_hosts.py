#!/usr/bin/env python3
"""RECEIPT r16: an approval and its withdrawal end CONFIRMED on both hosts.

The bar's verdict is a remote write, and `remote_writes` confirms one only on a
content hash **it read from the object**. The hosts therefore have to answer the
hash of the fact the write states, rebuilt from what the platform shows in that
read -- never copied from the intent. This file drives the **real** host classes
(`hosts.GitHubHost`, `hosts.BitbucketHost`) over the platform double, through the
shipped `approval.approve_one` / `approval.revoke` and the one `RemoteWriter`:

  * an approval, and its withdrawal, end CONFIRMED on both dialects;
  * approve, withdraw, approve again on one head are three acts, three sends,
    three CONFIRMED rows, and a repeat of each sends nothing (the latest state
    decides: the key carries the act's occasion);
  * a run of another App, a run on another commit, or a conclusion that is
    neither green nor blocking does not confirm, and neither does a Bitbucket
    read that states no participants (an incomplete read proves nothing);
  * killed inside the write, the next run settles CONFIRMED with one send, one
    object on the platform and one result row.

The double is the platform (`platform_double`); nothing here plays the
governor's own writers.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_bar_approval_hosts.py" -v
"""
import contextlib
import json
import re
import shutil
import sys
import tempfile
import time
import unittest
from collections import namedtuple
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema as schema  # noqa: E402
import approval  # noqa: E402
import hosts  # noqa: E402
import platform_double as double  # noqa: E402
import refusal  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
LANE = "s3/r16"
HEAD = double.HEAD_SHA
BASE = double.BASE_SHA
#: The account each dialect states for the governor (`gh-app:<slug>` on GitHub,
#: the account id on Bitbucket), which is what `approve_one` looks for.
ACCOUNT = {"github": "gh-app:%s" % double.APP, "bitbucket": "acc-gov"}
Read = namedtuple("Read", "pr")
Verdict = namedtuple("Verdict", "approved reasons")


def _template():
    """One migrated store per process; a world copies it."""
    if not getattr(_template, "root", None):
        root = Path(tempfile.mkdtemp(prefix="bvh-r16-store-"))
        (root / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        conn = schema.open_control(root / "control.db", create=True)
        import incidents_migrate
        incidents_migrate.import_json(conn)
        conn.close()
        _template.root = root
    return _template.root


class World:
    """One platform, one real host, one store, one writer -- per dialect."""

    def __init__(self, test, dialect, state=None, db=None):
        self.dialect = dialect
        self.root = Path(tempfile.mkdtemp(prefix="bvh-r16-"))
        test.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        origin = _template()
        for name in ("control.db", "control.db-wal", "control.db-shm",
                     "incidents.json"):
            if (origin / name).exists():
                shutil.copyfile(str(origin / name), str(self.root / name))
        self.state = state or double.platform()
        if not self.state.prs:
            self.state.branches["topic"] = HEAD
            self.state.add_pr("topic", double.BASE_BRANCH, "a change", "")
        self.number = sorted(self.state.prs)[0]
        self.db = db or (self.root / "control.db")
        self.host = self.make_host()
        self.conn = schema.open_control(self.db, create=False)
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                               policy=POLICY)
        self.leases = leases_module.LeaseStore(self.db)
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=LANE, policy=POLICY, repo=double.REPO,
            settle_seconds=30, clock=time.time, sleep=lambda seconds: None,
            lease_store=self.leases)
        test.addCleanup(self.close)

    def make_host(self, transport=None):
        if transport is None:
            transport = (double.github(self.state)
                         if self.dialect == "github"
                         else double.bitbucket(self.state))
        if self.dialect == "github":
            return hosts.GitHubHost(transport, double.REPO,
                                    principal=double.APP)
        return hosts.BitbucketHost(transport, double.REPO)

    def gated(self):
        return self.gate.gated_code_host(self.host)

    def close(self):
        for handle in (self.writer, self.leases, self.conn):
            try:
                handle.close()
            except Exception:                      # noqa: BLE001 - cleanup
                pass

    def head(self):
        return self.host.pr_state(self.number).head_sha

    def read(self):
        return Read(self.host.pr_state(self.number))

    def approve(self):
        return approval.approve_one(
            self.gated(), self.read(), Verdict(True, ()),
            writer=self.writer, settle=30, account=ACCOUNT[self.dialect])

    def withdraw(self, why="a base move"):
        return approval.revoke(
            self.gated(), self.number, self.head(),
            reason=refusal.make("base_moved", self.number, why),
            writer=self.writer, settle=30)

    def rows(self, kind="approval"):
        return [dict(one) for one in self.conn.execute(
            "SELECT i.intent_id, i.key, i.kind, i.state, i.body_hash, "
            "r.outcome, r.remote_id, r.read_back FROM remote_write_intents i "
            "LEFT JOIN remote_write_results r ON r.intent_id = i.intent_id "
            "WHERE i.kind=? ORDER BY i.rowid", (kind,))]

    def confirmed(self):
        return [one for one in self.rows() if one["state"] == "CONFIRMED"]

    def runs(self):
        return list(self.state.checks.get(self.head(), []))

    def approvals(self):
        out = []
        for entry in self.state.reviews.get(self.number, ()):
            if entry.get("state") == "APPROVED":
                out.append(entry)
        return out

    def kill_after(self, name):
        """The host's act lands, and the process dies before its result row."""
        original = getattr(self.host, name)

        def lost(*args):
            original(*args)
            raise KeyboardInterrupt("killed before the result row")

        setattr(self.host, name, lost)
        return original

    def failure_checks(self, head=HEAD):
        """How many withdrawals stand on a head: the blocking runs of ours."""
        return [one for one in self.state.checks.get(head, ())
                if str(one.get("conclusion")) == "failure"]


def post_run(state, sha, summary, app=double.APP, conclusion="success",
             status="completed"):
    """One governor-bar check, in the platform's own shape."""
    state.next_check += 1
    state.checks.setdefault(sha, []).append({
        "id": state.next_check, "name": double.GOVERNOR_CHECK,
        "head_sha": sha, "status": status, "conclusion": conclusion,
        "output": {"title": double.GOVERNOR_CHECK, "summary": summary},
        "app": {"slug": app, "id": state.app_ids.get(app, 0)},
        "started_at": "2026-12-24T10:00:00Z"})


class DropField:
    """A transport that answers one pull request without one field."""

    def __init__(self, inner, suffix, field):
        self.inner = inner
        self.suffix = suffix
        self.field = field

    def __call__(self, method, url, headers, payload):
        answer = self.inner(method, url, headers, payload)
        if method == "GET" and url.split("?")[0].endswith(self.suffix):
            body = json.loads(answer.body or b"{}")
            body.pop(self.field, None)
            return double.Answer(200, body)
        return answer


class Absence(unittest.TestCase):
    """r17 (1): the state may settle a withdrawal; the row claims no object.

    Bitbucket shows no object for a withdrawal -- what it shows is the *absence*
    of our approval -- so the state may end the row, but the ledger must not
    claim an act or an object: `remote_id` stays empty and the read-back says in
    words what was read. GitHub's withdrawal is its own check and stays as it is.
    """

    def test_a_bitbucket_withdrawal_claims_no_object_and_says_what_it_read(self):
        world = World(self, "bitbucket")
        world.approve()
        world.withdraw()
        rows = world.rows()
        self.assertEqual([one["state"] for one in rows],
                         ["CONFIRMED", "CONFIRMED"], rows)
        out = rows[-1]
        self.assertFalse(out["remote_id"],
                         "the row claims an object that was never posted: %s"
                         % (out,))
        self.assertEqual(out["body_hash"], approval.fact_hash(
            world.number, HEAD, approval.WITHDRAWN), out)
        self.assertNotEqual(str(out["read_back"]), str(out["body_hash"]),
                            "the read-back claims a content read")
        # r22: the row carries the platform's own answer to the DELETE
        self.assertIn("delete", str(out["read_back"]).lower(), out)
        self.assertIn("204", str(out["read_back"]), out)
        self.assertTrue(rows[0]["remote_id"],
                        "the approval's own object was dropped: %s" % (rows[0],))

    def test_a_github_withdrawal_still_carries_its_own_object(self):
        world = World(self, "github")
        world.approve()
        world.withdraw()
        out = world.rows()[-1]
        self.assertTrue(out["remote_id"], out)
        self.assertEqual(str(out["read_back"]), str(out["body_hash"]), out)


class Order(unittest.TestCase):
    """r17 (2): the withdrawal settles the approval it supersedes, first."""

    def killed(self, world, name):
        """The host's own act lands, and the process dies before its result row."""
        original = getattr(world.host, name)

        def lost(*args):
            original(*args)
            raise KeyboardInterrupt("killed before the result row")

        setattr(world.host, name, lost)
        return original

    def test_a_withdrawal_settles_the_open_approval_it_ends(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                original = self.killed(world, "approve")
                with self.assertRaises(KeyboardInterrupt):
                    world.approve()
                world.host.approve = original
                self.assertEqual([one["state"] for one in world.rows()],
                                 ["OUTCOME_UNKNOWN"], world.rows())
                out = world.withdraw()
                self.assertEqual(out.state, "revoked", out.as_dict())
                rows = world.rows()
                self.assertEqual([one["state"] for one in rows],
                                 ["CONFIRMED", "CONFIRMED"],
                                 "the approval it ends was left open: %s" % (rows,))
                self.assertEqual([one["outcome"] for one in rows],
                                 ["LANDED", "LANDED"], rows)

    def test_an_approval_older_than_a_withdrawal_is_refused_by_name(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                world.approve()                       # act 1, confirmed
                original = self.killed(world, "revoke_approval")
                with self.assertRaises(KeyboardInterrupt):
                    world.withdraw()                  # act 2, sent, row open
                world.host.revoke_approval = original
                again = world.approve()
                self.assertEqual(again.state, "refused", again.as_dict())
                self.assertEqual(again.codes, ["approval_superseded"],
                                 again.as_dict())
                self.assertFalse(again.wrote, again.as_dict())
                if dialect == "bitbucket":
                    self.assertEqual(world.approvals(), [],
                                     "the withdrawn approval was posted again")
                else:
                    self.assertEqual(len(world.runs()), 2,
                                     "a third check was posted: %s"
                                     % (world.runs(),))


class Findings(unittest.TestCase):
    """r17 (4): the findings check is found where the bar posts it.

    `post_findings` writes the list as the `governor-bar-findings` check on the
    **code host**; the look-up read comments, so a findings row could never
    settle on either adapter, and a second post wrote a second check.
    """

    def test_the_findings_check_is_found_on_every_host(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                pr = world.host.pr_state(world.number)
                one = approval.post_findings(
                    world.gated(), pr, ["one open finding, no failing test"],
                    writer=world.writer, settle=30)
                self.assertEqual(one.state, "approved", one.as_dict())
                row = world.rows("status_write")[-1]
                self.assertEqual(row["state"], "CONFIRMED", row)
                self.assertEqual(row["outcome"], "LANDED", row)
                found = world.host.lookup_by_key(one.key)
                self.assertEqual(found.kind, "check", found)
                self.assertEqual(found.body_hash, row["body_hash"], found)
                again = approval.post_findings(
                    world.gated(), pr, ["one open finding, no failing test"],
                    writer=world.writer, settle=30)
                self.assertEqual(again.state, "already", again.as_dict())
                if dialect == "github":
                    self.assertEqual(
                        len([one for one in world.state.checks.get(HEAD, ())
                             if one["name"] == approval.FINDINGS_CHECK]), 1,
                        "the list was posted twice")
                else:
                    self.assertEqual(
                        len([one for one in world.state.statuses.get(HEAD, ())
                             if one.get("key") == approval.FINDINGS_CHECK]), 1,
                        "the list was posted twice")

    def test_the_findings_key_is_the_code_host_s_whatever_its_kind(self):
        """One function answers the side, from the intent's own key."""
        intent = namedtuple("Intent", "key kind")(
            "%s:findings:3:%s" % (approval.KEY_PREFIX, HEAD), "status_write")
        self.assertEqual(remote_writes.adapter_of(intent), "code_host")
        self.assertEqual(
            remote_writes.adapter_of(namedtuple("Intent", "key kind")(
                "bvh:page:release_changed:abc", "page")), "tracker")
        self.assertEqual(
            remote_writes.adapter_of(namedtuple("Intent", "key kind")(
                "bvh:s6-done:PROJ-1:1", "status_write")), "tracker")
        self.assertEqual(
            remote_writes.adapter_of(namedtuple("Intent", "key kind")(
                "bvh:bar-approve:3:%s:1" % HEAD, "approval")), "code_host")


class LongList(unittest.TestCase):
    """r18 (1): a findings list longer than one text is never cut silently.

    Bitbucket's status takes 255 characters and a check run 65535: a list over
    the status's limit went whole into a **comment on the commit** (with its key
    line, so the look-up reads it there), the status saying how many characters
    stand in it; a list over the platform's one text at all ends with a line that
    states how much is not shown, and that fitted text is the intent's body --
    what is hashed is exactly what is sent.
    """

    def findings(self, count=2, size=200):
        return ["finding %d: %s" % (number, "x" * size)
                for number in range(count)]

    def sent(self, world):
        """The platform's own copy of the list: (text, where)."""
        if world.dialect == "bitbucket":
            comments = world.state.commit_comments.get(HEAD, [])
            if comments:
                return comments[-1]["content"]["raw"], "comment"
            for one in world.state.statuses.get(HEAD, ()):
                if one.get("key") == approval.FINDINGS_CHECK:
                    return str(one.get("description") or ""), "status"
            return "", "none"
        for one in reversed(world.state.checks.get(HEAD, ())):
            if one.get("name") == approval.FINDINGS_CHECK:
                return str(((one.get("output") or {}).get("summary")) or ""), "check"
        return "", "none"

    def test_a_list_over_the_status_limit_goes_whole_into_a_comment(self):
        world = World(self, "bitbucket")
        pr = world.host.pr_state(world.number)
        one = approval.post_findings(world.gated(), pr, self.findings(),
                                     writer=world.writer, settle=30)
        self.assertEqual(one.state, "approved", one.as_dict())
        row = world.rows("status_write")[-1]
        self.assertEqual(row["state"], "CONFIRMED", row)
        comments = world.state.commit_comments.get(HEAD, [])
        self.assertEqual(len(comments), 1, comments)
        raw = comments[0]["content"]["raw"]
        self.assertIn(row["key"], raw, "the comment does not carry its key line")
        self.assertEqual(row["body_hash"],
                         remote_writes.body_hash(raw),
                         "the row's content is not what stands in the comment")
        status = [one for one in world.state.statuses.get(HEAD, ())
                  if one.get("key") == approval.FINDINGS_CHECK][-1]
        description = str(status.get("description") or "")
        self.assertLessEqual(len(description), 255, description)
        self.assertIn("comment", description.lower(), description)
        self.assertIn(str(len(raw)), description,
                      "the status does not say how much stands in the comment")
        again = approval.post_findings(world.gated(), pr, self.findings(),
                                       writer=world.writer, settle=30)
        self.assertEqual(again.state, "already", again.as_dict())
        self.assertEqual(len(world.state.commit_comments.get(HEAD, [])), 1,
                         "a second comment was written")

    def test_a_list_over_the_status_limit_fits_a_github_check(self):
        world = World(self, "github")
        pr = world.host.pr_state(world.number)
        one = approval.post_findings(world.gated(), pr, self.findings(),
                                     writer=world.writer, settle=30)
        self.assertEqual(one.state, "approved", one.as_dict())
        row = world.rows("status_write")[-1]
        self.assertEqual(row["state"], "CONFIRMED", row)
        text, where = self.sent(world)
        self.assertEqual(where, "check", text[:40])
        self.assertGreater(len(text), 255, "the list was cut to the status's size")
        self.assertEqual(row["body_hash"],
                         remote_writes.body_hash(
                             remote_writes.body_with_key(text, row["key"])),
                         "the check's text is not the intent's content")

    def test_the_comment_is_written_before_the_status(self):
        world = World(self, "bitbucket")
        pr = world.host.pr_state(world.number)
        approval.post_findings(world.gated(), pr, self.findings(),
                               writer=world.writer, settle=30)
        posts = [one[1] for one in world.state.calls
                 if one[0] == "POST" and ("comments" in one[1]
                                          or "statuses" in one[1])]
        self.assertEqual(len(posts), 2, posts)
        self.assertIn("comments", posts[0], posts)
        self.assertIn("statuses", posts[1], posts)

    def test_a_kill_between_the_two_writes_is_settled_by_the_comment(self):
        world = World(self, "bitbucket")
        pr = world.host.pr_state(world.number)
        approval.post_findings(world.gated(), pr, self.findings(),
                               writer=world.writer, settle=30)
        # the kill landed between the comment and the status: the status is gone
        world.state.statuses[HEAD] = [
            one for one in world.state.statuses.get(HEAD, ())
            if one.get("key") != approval.FINDINGS_CHECK]
        row = world.rows("status_write")[-1]
        # one part missing means the object is not there: not found, never
        # "confirmed by the comment alone" -- the pointer would be lost for good
        with self.assertRaises(ifc.InterfaceRefused):
            world.host.lookup_by_key(row["key"])
        whole, where = self.sent(world)
        self.assertEqual(where, "comment")
        tail = "\n" + row["key"]
        self.assertTrue(whole.endswith(tail), whole[-60:])
        world.host.post_check(HEAD, approval.FINDINGS_CHECK, "neutral",
                              whole[:-len(tail)], row["key"])
        found = world.host.lookup_by_key(row["key"])
        self.assertEqual(found.body_hash, row["body_hash"], found)
        self.assertEqual(len(world.state.commit_comments.get(HEAD, [])), 1,
                         "the rewrite wrote a second comment")
        self.assertEqual(len(world.state.statuses[HEAD]), 1,
                         "the missing status was not written exactly once")

    def test_the_same_findings_in_another_order_are_one_object(self):
        """r23 (6): the digest is over the sorted lines; the text keeps the order."""
        world = World(self, "github")
        pr = world.host.pr_state(world.number)
        first = approval.post_findings(world.gated(), pr,
                                       ["B: second finding", "A: first finding"],
                                       writer=world.writer, settle=30)
        self.assertEqual(first.state, "approved", first.as_dict())
        again = approval.post_findings(world.gated(), pr,
                                       ["A: first finding", "B: second finding"],
                                       writer=world.writer, settle=30)
        self.assertEqual(again.state, "already",
                         "the same set in another order is a second object: %s"
                         % (again.as_dict(),))
        self.assertEqual(len([one for one in world.state.checks.get(HEAD, ())
                              if one.get("name") == approval.FINDINGS_CHECK]), 1,
                         "two lists stand for one set")

    def test_a_list_that_becomes_empty_is_posted_once(self):
        """r23 (5): an empty list is "no open findings" for that head, once, and
        only when a list stood there before."""
        world = World(self, "github")
        pr = world.host.pr_state(world.number)
        nothing = approval.post_findings(world.gated(), pr, [],
                                         writer=world.writer, settle=30)
        self.assertEqual(nothing.state, "already",
                         "an empty list with nothing to retract wrote: %s"
                         % (nothing.as_dict(),))
        first = approval.post_findings(world.gated(), pr, ["F1: one finding"],
                                       writer=world.writer, settle=30)
        self.assertEqual(first.state, "approved", first.as_dict())
        empty = approval.post_findings(world.gated(), pr, [],
                                       writer=world.writer, settle=30)
        self.assertEqual(empty.state, "approved",
                         "the retracted list was not posted: %s"
                         % (empty.as_dict(),))
        texts = [str((one.get("output") or {}).get("summary") or "")
                 for one in world.state.checks.get(HEAD, ())
                 if one.get("name") == approval.FINDINGS_CHECK]
        self.assertTrue(any(approval.NO_FINDINGS in one for one in texts),
                        texts)
        twice = approval.post_findings(world.gated(), pr, [],
                                       writer=world.writer, settle=30)
        self.assertEqual(twice.state, "already",
                         "the empty list was posted twice: %s" % (twice.as_dict(),))


    def test_a_list_longer_than_the_platform_takes_ends_with_a_line(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                pr = world.host.pr_state(world.number)
                one = approval.post_findings(world.gated(), pr, ["y" * 70000],
                                             writer=world.writer, settle=30)
                self.assertEqual(one.state, "approved", one.as_dict())
                row = world.rows("status_write")[-1]
                self.assertEqual(row["state"], "CONFIRMED", row)
                text, where = self.sent(world)
                self.assertIn(where, ("comment", "check"), where)
                self.assertIn("do not fit", text,
                              "the text was cut without a word")
                self.assertLessEqual(len(text), 65535, len(text))
                self.assertEqual(row["body_hash"],
                                 remote_writes.body_hash(text)
                                 if where == "comment" else
                                 remote_writes.body_hash(
                                     remote_writes.body_with_key(
                                         text, row["key"])),
                                 "the row's content is not the text sent")


class NotKnown(unittest.TestCase):
    """r18 (2): a findings status that states no creator is not ours."""

    def test_a_status_with_no_creator_is_unknown_not_ours(self):
        world = World(self, "bitbucket")
        pr = world.host.pr_state(world.number)
        one = approval.post_findings(world.gated(), pr, ["one finding"],
                                     writer=world.writer, settle=30)
        self.assertEqual(one.state, "approved", one.as_dict())
        for row in world.state.statuses.get(HEAD, ()):
            if row.get("key") == approval.FINDINGS_CHECK:
                row.pop("creator", None)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            world.host.lookup_by_key(one.key)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                         caught.exception)


class UnreadablePending(unittest.TestCase):
    """r18 (3): a store that cannot list its open rows still withdraws."""

    def test_a_failed_listing_never_withholds_the_withdrawal(self):
        world = World(self, "github")
        world.approve()
        real = world.writer

        class Blind:
            def __getattr__(self, name):
                return getattr(real, name)

            def pending(self):
                raise RuntimeError("the store cannot be read")

        out = approval.revoke(
            world.gated(), world.number, world.head(),
            reason=refusal.make("base_moved", world.number, "the test"),
            writer=Blind(), settle=30)
        self.assertEqual(out.state, "revoked", out.as_dict())


class Sealed(unittest.TestCase):
    """r20 (15): a re-read that shows no approval is not an approval.

    `_seen(view, "")` answered `None` for an empty list (`bool(()) or None`), so a
    caller with no account configured had `is False` fail and `approve_one`
    returned "approved" with zero approvals on the host.
    """

    def test_a_reread_with_no_approval_is_not_an_approval(self):
        import dataclasses
        world = World(self, "github")
        original = world.host.approve
        written = {"done": False}

        def approve_then_lose(number, head, key):
            answer = original(number, head, key)
            written["done"] = True          # the write landed ...
            return answer

        original_state = world.host.pr_state

        def pr_state(number):
            view = original_state(number)
            if written["done"]:             # ... and the re-read states no approval
                world.state.checks.clear()
                return dataclasses.replace(view, approvals=())
            return view

        world.host.approve = approve_then_lose
        world.host.pr_state = pr_state
        one = approval.approve_one(world.gated(), world.read(), Verdict(True, ()),
                                   writer=world.writer, settle=30, account=None)
        self.assertNotEqual(one.state, "approved", one.as_dict())
        self.assertFalse(one.host.get("approvals"),
                         "an approval was claimed with none on the host: %s"
                         % (one.as_dict(),))


class WithdrawalRow(unittest.TestCase):
    """r20 (11): the push-in-window withdrawal is *the* withdrawal -- a revoke key,
    an intent row, and the same retry rules. r20 (13): the open approval is
    settled first, so the withdrawal's occasion counts it."""

    def moved(self, world):
        """The head moves after the approval's write and before its re-read."""
        import dataclasses
        moved = "c" * 40
        flag = {"moved": False}
        original_approve = world.host.approve
        original_state = world.host.pr_state

        def approve(number, head, key):
            answer = original_approve(number, head, key)
            flag["moved"] = True
            # the platform itself states the new head (Bitbucket's withdrawal
            # reads the pull request resource, not this host's pr_state)
            world.state.prs[world.number]["head"] = moved
            world.state.branches["topic"] = moved
            return answer

        def pr_state(number):
            view = original_state(number)
            return (dataclasses.replace(view, head_sha=moved)
                    if flag["moved"] else view)

        world.host.approve = approve
        world.host.pr_state = pr_state
        return moved

    def test_a_head_that_moves_between_the_write_and_the_re_read_is_withdrawn(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                moved = self.moved(world)
                one = world.approve()
                self.assertEqual(one.state, "revoked", one.as_dict())
                rows = world.rows()
                states = [(approval.parse_key(row["key"]).state, row["state"])
                          for row in rows]
                self.assertIn((approval.WITHDRAWN, "CONFIRMED"), states,
                              "the withdrawal has no intent row: %s" % (rows,))
                if dialect == "github":
                    self.assertEqual(len(world.failure_checks()), 1,
                                     world.failure_checks())
                world.host.pr_state = world.make_host().pr_state
                world.host.approve = world.make_host().approve
                world.state.branches["topic"] = HEAD
                world.state.prs[world.number]["head"] = HEAD   # the head reverts
                again = world.approve()
                self.assertIn(again.state, ("approved", "already"),
                              "the head can never be approved again: %s"
                              % (again.as_dict(),))
                self.assertTrue(world.host.pr_state(world.number).approvals,
                                "no verdict of ours stands after the revert")
                del moved

    def test_the_open_approval_is_settled_before_the_occasion_is_chosen(self):
        world = World(self, "github")
        original = world.kill_after("approve")
        with self.assertRaises(KeyboardInterrupt):
            world.approve()
        world.host.approve = original
        self.assertEqual([one["outcome"] for one in world.rows()],
                         ["OUTCOME_UNKNOWN"], world.rows())
        first = world.withdraw()
        self.assertEqual(first.state, "revoked", first.as_dict())
        rows = world.rows()
        self.assertEqual([approval.parse_key(row["key"]).occasion
                          for row in rows], [1, 2],
                         "the withdrawal did not count the approval it ends: %s"
                         % (rows,))
        second = world.withdraw()
        self.assertEqual(second.state, "revoked", second.as_dict())
        self.assertEqual(len(world.failure_checks()), 1,
                         "a second withdrawal was posted: %s"
                         % (world.failure_checks(),))


class PushInWindow(unittest.TestCase):
    """S3-N7: a Bitbucket withdrawal ends the request's approval, or says why not.

    A Bitbucket approval belongs to the **request**, so a push inside the window
    does not move it out of reach: the DELETE is made unless a later approval of
    ours stands at the head the request now carries (the ledger's holder decides
    that, never the host), and "revoked" is claimed only after the platform
    answered the DELETE and the re-read shows our account no longer approving.
    GitHub is unchanged: its approval is the check at the head, and a move is
    settled by the blocking check there.
    """

    MOVED = "c" * 40

    def move(self, world, head=None):
        """The platform pushes the pull request to another head."""
        head = head or self.MOVED
        world.state.prs[world.number]["head"] = head
        world.state.branches["topic"] = head
        return head

    def test_a_push_between_the_approval_and_the_re_read_is_a_withdrawal(self):
        """Red when the withdrawal is claimed and the approval is still live."""
        world = World(self, "bitbucket")
        original = world.host.approve

        def approve(number, head, key):
            answer = original(number, head, key)     # the approval lands at A
            self.move(world)                         # the push follows it
            return answer

        world.host.approve = approve
        one = world.approve()
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertEqual(world.approvals(), [],
                         "the governor's approval still stands on the "
                         "unevaluated head: %s" % (world.approvals(),))
        head = world.host.pr_state(world.number).head_sha
        self.assertEqual(head, self.MOVED)

    def test_a_push_before_approve_s_own_re_read_still_ends_it(self):
        """Red when the rollback answers "the request has left the head" and
        leaves the approval it gave a moment ago standing."""
        world = World(self, "bitbucket")
        inner = double.bitbucket(world.state)

        def transport(method, url, headers, payload):
            answer = inner(method, url, headers, payload)
            if method == "POST" and url.endswith("/approve"):
                self.move(world)                     # the push, mid-approve
            return answer

        world.host = world.make_host(transport=transport)
        one = world.approve()
        self.assertNotEqual(one.state, "approved", one.as_dict())
        self.assertEqual(world.approvals(), [],
                         "the rollback left the approval standing: %s"
                         % (world.approvals(),))

    def test_a_push_at_the_delete_still_ends_it(self):
        """Red when the DELETE is skipped "because the head moved" after the read."""
        world = World(self, "bitbucket")
        inner = double.bitbucket(world.state)

        def transport(method, url, headers, payload):
            if method == "DELETE" and url.endswith("/approve"):
                self.move(world)                     # the push, at the DELETE
            return inner(method, url, headers, payload)

        world.host = world.make_host(transport=transport)
        world.approve()
        one = world.withdraw()
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertEqual(world.approvals(), [], world.approvals())

    def test_a_later_approval_of_ours_at_the_new_head_stays(self):
        """Red when a stale withdrawal for the old head deletes the approval a
        later act gave at the head the request now carries."""
        world = World(self, "bitbucket")
        world.approve()                              # A
        moved = self.move(world)                     # the push
        gone = approval.revoke(world.gated(), world.number, HEAD,
                               reason=refusal.make("base_moved", world.number,
                                                   "a base move"),
                               writer=world.writer, settle=30)
        self.assertEqual(gone.state, "revoked", gone.as_dict())
        self.assertEqual(world.approvals(), [], world.approvals())
        later = world.approve()                      # B, a later act of ours
        self.assertEqual(later.state, "approved", later.as_dict())
        self.assertTrue(world.approvals(), "the later approval never landed")
        # the stale withdrawal for A is sent again (a retry): B's approval stays
        again = approval.revoke(world.gated(), world.number, HEAD,
                                reason=refusal.make("base_moved", world.number,
                                                    "a base move, retried"),
                                writer=world.writer, settle=30)
        self.assertEqual(again.state, "superseded", again.as_dict())
        self.assertIn("later approval", str(again.reasons), again.as_dict())
        self.assertTrue(world.approvals(),
                        "the stale withdrawal deleted the newer head's approval")
        self.assertEqual(world.host.pr_state(world.number).head_sha, moved)

    def test_a_failed_delete_leaves_the_approval_and_claims_nothing(self):
        world = World(self, "bitbucket")
        world.approve()
        world.state.delete_status = 500
        one = world.withdraw()
        self.assertNotEqual(one.state, "revoked", one.as_dict())
        self.assertTrue(world.approvals(), "the approval is not the delete's")
        self.assertNotEqual(world.rows()[-1]["state"], "CONFIRMED", world.rows())

    def test_github_is_unchanged(self):
        """A GitHub approval is the check at the head: a move is a blocking check."""
        world = World(self, "github")
        original = world.host.approve

        def approve(number, head, key):
            answer = original(number, head, key)
            self.move(world)
            return answer

        world.host.approve = approve
        one = world.approve()
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertEqual(len(world.failure_checks()), 1, world.failure_checks())


class Answered(unittest.TestCase):
    """r22 (5a): on Bitbucket a withdrawal is confirmed only when the platform
    **answered** the DELETE and the absence is read after it.

    A DELETE that failed, or whose answer never came back, is unknown: the row
    stays open, and the next sweep sends it again (a repeated DELETE at one head
    is safe). The reader's case 5a -- a failed DELETE with a 200 that shows no
    approval -- is here: it used to print "revoked" with the approval live.
    """

    class Transport:
        """Bitbucket with the DELETE failing and the request read stale."""

        def __init__(self, inner, number):
            self.inner = inner
            self.number = int(number)
            self.fail = True
            self.stale = True

        def __call__(self, method, url, headers, payload):
            if method == "DELETE" and url.endswith("/approve") and self.fail:
                return double.Answer(500, {"type": "error", "error": {}})
            reply = self.inner(method, url, headers, payload)
            if method == "GET" and url.split("?")[0].endswith(
                    "/pullrequests/%d" % self.number) and self.stale:
                body = json.loads(reply.body or b"{}")
                body["participants"] = []
                return double.Answer(200, body)
            return reply

    def test_a_failed_delete_is_not_a_withdrawal(self):
        world = World(self, "bitbucket")
        world.approve()
        transport = self.Transport(double.bitbucket(world.state), world.number)
        world.host = world.make_host(transport=transport)
        one = world.withdraw()
        transport.stale = False
        self.assertNotEqual(one.state, "revoked",
                            "a failed DELETE was called a withdrawal: %s"
                            % (one.as_dict(),))
        rows = world.rows()
        out = rows[-1]
        self.assertEqual(approval.parse_key(out["key"]).state,
                         approval.WITHDRAWN, rows)
        self.assertNotEqual(out["state"], "CONFIRMED",
                            "the row confirmed without an answer: %s" % (out,))
        self.assertTrue(world.host.pr_state(world.number).approvals,
                        "the approval stands on the platform")

    def test_an_answer_never_read_is_sent_again(self):
        world = World(self, "bitbucket")
        world.approve()
        original = world.host.revoke_approval

        def lost(number, key):
            original(number, key)          # the DELETE landed ...
            raise KeyboardInterrupt("killed before the answer")   # ... unread

        world.host.revoke_approval = lost
        with self.assertRaises(KeyboardInterrupt):
            world.withdraw()
        world.host.revoke_approval = original
        rows = world.rows()
        self.assertNotEqual(rows[-1]["state"], "CONFIRMED",
                            "a withdrawal with no answer confirmed: %s" % (rows,))
        # the window passes with the answer still missing: written again
        world.conn.execute("UPDATE remote_write_results SET written_at=? WHERE "
                           "intent_id=?", ("2000-01-01T00:00:00Z",
                                           rows[-1]["intent_id"]))
        world.conn.commit()
        world.writer.reconcile(world.gated())
        again = world.rows()
        self.assertEqual(again[-1]["outcome"], "NOT_FOUND",
                         "the unanswered write was not marked for a resend: %s"
                         % (again,))
        retry = world.withdraw()
        self.assertEqual(retry.state, "revoked", retry.as_dict())
        final = world.rows()[-1]
        self.assertEqual(final["state"], "CONFIRMED", final)
        self.assertIn("204", str(final["read_back"]),
                      "the row does not carry the platform's answer: %s"
                      % (final,))


class OneAct(unittest.TestCase):
    """r20 (8): the check, the look-up and the send of one pull request are one
    act under the writer's held lease -- another governor's withdrawal cannot
    complete between them."""

    def test_a_withdrawal_inside_another_act_is_refused_and_retried(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                second = World(self, dialect, state=world.state, db=world.db)
                fired = []
                real = world.writer.intents

                def intents(state=None):
                    rows = real(state)
                    if not fired and state is None:   # inside the check
                        fired.append(second.withdraw())
                    return rows

                world.writer.intents = intents
                one = world.approve()
                self.assertEqual(one.state, "approved", one.as_dict())
                self.assertTrue(fired, "the window was never entered")
                self.assertNotEqual(fired[0].state, "revoked",
                                    "a withdrawal completed inside another act: %s"
                                    % (fired[0].as_dict(),))
                again = second.withdraw()
                self.assertEqual(again.state, "revoked", again.as_dict())
                self.assertEqual(world.approvals(), [],
                                 "the approval stood after the withdrawal")


class Retry(unittest.TestCase):
    """r20 (9): a retry after NOT_FOUND looks the key up first.

    The row's window passed with the object invisible; a blind retry posts a
    second object for one key.
    """

    def test_a_retry_after_not_found_does_not_post_a_second_object(self):
        world = World(self, "github")
        original = world.kill_after("approve")
        with self.assertRaises(KeyboardInterrupt):
            world.approve()
        world.host.approve = original
        row = world.rows()[0]
        # the window passed while the host did not show the object
        world.conn.execute("UPDATE remote_write_results SET written_at=?",
                           ("2000-01-01T00:00:00Z",))
        world.conn.commit()
        blind = world.host.lookup_by_key

        def missing(key):
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, key)

        world.host.lookup_by_key = missing
        world.writer.reconcile(world.gated())
        self.assertEqual(world.rows()[0]["outcome"], "NOT_FOUND", world.rows())
        world.host.lookup_by_key = blind
        self.assertEqual(len(world.runs()), 1, world.runs())

        def call(gated, key):
            return gated.approve(world.number, HEAD, key)

        outcome = world.writer.send(
            world.gated(), call, kind="approval", target=str(world.number),
            body=approval.fact(world.number, HEAD, approval.APPROVED),
            key=row["key"], ttl_seconds=30)
        self.assertFalse(getattr(outcome, "sent", False),
                         "the retry sent the write again")
        self.assertEqual(len(world.runs()), 1,
                         "a second object was posted: %s" % (world.runs(),))
        self.assertEqual(world.rows()[0]["state"], "CONFIRMED", world.rows())


class Lists(unittest.TestCase):
    """r20 (7a, 7b, 7d): a findings list's word comes from the outcome and from
    what the host states now; a changed list is a new object."""

    def lists(self, count=1, tag="F"):
        return ["%s%d: a finding with no failing test" % (tag, number)
                for number in range(count)]

    def test_a_refused_write_is_not_approved(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)

                def refused(*args):
                    raise ifc.InterfaceRefused("CodeHost", "post_check",
                                               ifc.CHECK_REFUSED, "down")

                world.host.post_check = refused
                one = approval.post_findings(
                    world.gated(), world.host.pr_state(world.number),
                    self.lists(2), writer=world.writer, settle=30)
                self.assertNotEqual(one.state, "approved", one.as_dict())
                self.assertIn("adapter_unknown", one.codes, one.as_dict())

    def test_a_list_the_host_no_longer_states_is_not_approved(self):
        world = World(self, "github")
        pr = world.host.pr_state(world.number)
        first = approval.post_findings(world.gated(), pr, self.lists(1),
                                       writer=world.writer, settle=30)
        self.assertEqual(first.state, "approved", first.as_dict())
        world.state.checks.clear()          # the list is deleted on the host
        again = approval.post_findings(world.gated(), pr, self.lists(1),
                                       writer=world.writer, settle=30)
        self.assertNotEqual(again.state, "approved",
                            "a list that is not there was called written: %s"
                            % (again.as_dict(),))
        self.assertIn("adapter_unknown", again.codes, again.as_dict())

    def test_a_list_written_before_the_digest_is_still_read(self):
        """r20 (7d): a key without the digest -- a list written before it -- is
        read as it always was; the digest only narrows a key that carries one."""
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                text = ("Findings, listed for the merge decision (COU-4): "
                        "- F0: one finding, from before the digest key")
                old_key = "%s:findings:%s:%s" % (approval.KEY_PREFIX,
                                                 world.number, HEAD)
                world.host.post_check(HEAD, approval.FINDINGS_CHECK, "neutral",
                                      text, old_key)
                found = world.host.lookup_by_key(old_key)
                self.assertEqual(found.kind, "check", found)
                self.assertEqual(
                    found.body_hash,
                    remote_writes.body_hash(
                        remote_writes.body_with_key(text, old_key)),
                    "the old key's own row no longer reads back")
                self.assertNotEqual(approval.findings_key(world.number, HEAD,
                                                          text), old_key,
                                    "the mint still writes the old shape")

    def test_a_changed_list_is_a_new_object_and_the_old_one_stays(self):
        world = World(self, "github")
        pr = world.host.pr_state(world.number)
        first = approval.post_findings(world.gated(), pr, self.lists(1),
                                       writer=world.writer, settle=30)
        self.assertEqual(first.state, "approved", first.as_dict())
        before = [one for one in world.state.checks.get(HEAD, ())
                  if one.get("name") == approval.FINDINGS_CHECK]
        second = approval.post_findings(world.gated(), pr,
                                        self.lists(1) + self.lists(1, "G"),
                                        writer=world.writer, settle=30)
        self.assertNotEqual(second.key, first.key,
                            "a changed list reused the old key")
        after = [one for one in world.state.checks.get(HEAD, ())
                 if one.get("name") == approval.FINDINGS_CHECK]
        self.assertEqual(len(before), 1, before)
        self.assertEqual(len(after), 2,
                         "the changed list was not posted beside the old one: %s"
                         % (after,))


class AfterTheWrite(unittest.TestCase):
    """r20 (4, first half): an approval that ends OUTCOME_UNKNOWN is re-read, and
    a moved head is withdrawn."""

    def test_an_unknown_approval_on_a_moved_head_is_withdrawn(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                moved = "c" * 40
                calls = {"approved": False}
                original = world.host.approve
                original_state = world.host.pr_state

                def approve(number, head, key):
                    calls["approved"] = True
                    return original(number, head, key)

                import dataclasses

                def pr_state(number):
                    view = original_state(number)
                    return (dataclasses.replace(view, head_sha=moved)
                            if calls["approved"] else view)

                world.host.approve = approve
                world.host.pr_state = pr_state
                blind = world.host.lookup_by_key
                once = {"blind": True}

                def missing(key):
                    if once["blind"]:          # the write's own settle sees nothing
                        once["blind"] = False
                        raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                                   ifc.KEY_LOOKUP_MISSING, key)
                    return blind(key)

                world.host.lookup_by_key = missing
                one = world.approve()
                world.host.lookup_by_key = blind
                self.assertEqual(one.state, "revoked", one.as_dict())
                self.assertIn("push_in_window", one.codes, one.as_dict())
                states = [(approval.parse_key(row["key"]).state
                           if approval.parse_key(row["key"]) else "", row["state"])
                          for row in world.rows()]
                self.assertIn((approval.WITHDRAWN, "CONFIRMED"), states, states)


class Narrow:
    """A GitHub transport whose compare answer stops at its own 300-file cap."""

    def __init__(self, inner, names):
        self.inner = inner
        self.names = list(names)

    def __call__(self, method, url, headers, payload):
        if "/compare/" in url:
            return double.Answer(200, {"files": [{"filename": one}
                                                 for one in self.names[:300]]})
        if "/pulls/" in url and "/files" in url:
            page = int((re.search(r"[?&]page=(\d+)", url) or [None, "1"])[1])
            rows = self.names[(page - 1) * 100:page * 100]
            links = (("Link", '<https://api.github.com/repos/example/repo/pulls/1/'
                      'files?per_page=100&page=%d>; rel="next"' % (page + 1)),)                 if page * 100 < len(self.names) else ()
            return double.Answer(200, [{"filename": one} for one in rows], links)
        return self.inner(method, url, headers, payload)


class Wide(unittest.TestCase):
    """r21 (finding 16): a sprint's pull request has more than 300 files; the
    compare answer stops there and the request's own list proves the count."""

    def test_a_request_over_the_compare_cap_is_read_from_its_own_files(self):
        world = World(self, "github")
        names = ["src/f%04d.py" % number for number in range(301)]
        host = world.make_host(transport=Narrow(double.github(world.state), names))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.changed_paths(BASE, HEAD)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        got = host.changed_paths(BASE, HEAD, number=world.number)
        self.assertEqual(len(got), 301, "the request's own files read short")
        self.assertEqual(got[0], names[0])
        self.assertEqual(got[-1], names[-1])

    def test_the_request_s_own_cap_is_still_a_refusal(self):
        world = World(self, "github")
        names = ["src/f%05d.py" % number for number in range(3000)]
        host = world.make_host(transport=Narrow(double.github(world.state), names))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.changed_paths(BASE, HEAD, number=world.number)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                         "the 3,000-file cap was not named")
        self.assertIn("3000", str(caught.exception.detail), caught.exception)


class Doubles(unittest.TestCase):
    """r20 (9), second half: two objects for one key is doubt, named, never the
    newest of them as if the write had landed once."""

    def test_two_lists_for_one_key_are_doubt(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                pr = world.host.pr_state(world.number)
                text = ("Findings, listed for the merge decision (COU-4): "
                        "- F0: one finding, posted twice")
                key = approval.findings_key(world.number, HEAD, text)
                world.host.post_check(HEAD, approval.FINDINGS_CHECK, "neutral",
                                      text, key)
                if dialect == "bitbucket":
                    # the host's own write is idempotent here; the duplicate is
                    # what a double send leaves, so it is put there by hand
                    rows = world.state.statuses[HEAD]
                    world.state.statuses[HEAD] = rows + [dict(rows[-1], uuid="dup")]
                else:
                    world.host.post_check(HEAD, approval.FINDINGS_CHECK,
                                          "neutral", text, key)
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    world.host.lookup_by_key(key)
                self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                                 caught.exception)
                self.assertIn("duplicate", str(caught.exception.detail).lower(),
                              caught.exception)


class Slow(unittest.TestCase):
    """r21 (4): the act asks for a lease that outlives it, and a host that spends
    its own time on every call cannot outlive it.

    The act's worst case is its host calls -- a withdrawal reads the request's
    head, writes the status, deletes and reads the object back, and the settle
    beside it does the same: eight calls at a sixty-second transport budget is
    480 s. A lease that ended inside the act would be finding 8 again, so the ask
    is `approval.ACT_LEASE_SECONDS` whatever the settle window says.
    """

    class Recording:
        """A writer that records the lease each act asks for."""

        def __init__(self, real):
            self.real = real
            self.asked = []
            self.held = 0

        def __getattr__(self, name):
            return getattr(self.real, name)

        def holding(self, ttl_seconds=60):
            self.asked.append(ttl_seconds)
            inner = self.real.holding(ttl_seconds)

            @contextlib.contextmanager
            def wrapper():
                self.held += 1
                try:
                    with inner as lease:
                        yield lease
                finally:
                    self.held -= 1
            return wrapper()

    def test_the_act_asks_for_a_lease_that_outlives_it(self):
        world = World(self, "github")
        world.approve()
        writer = self.Recording(world.writer)
        original = world.host.revoke_approval

        def slow(number, key):
            time.sleep(0.05)
            self.assertEqual(writer.held, 1,
                             "the lease was not held during the host's call")
            return original(number, key)

        world.host.revoke_approval = slow
        one = approval.revoke(world.gated(), world.number, world.head(),
                              reason=refusal.make("base_moved", world.number, "x"),
                              writer=writer, settle=1)
        self.assertEqual(one.state, "revoked", one.as_dict())
        self.assertEqual(writer.asked[0], approval.ACT_LEASE_SECONDS,
                         "a settle window was asked for as if it were the lease")
        self.assertGreaterEqual(approval.ACT_LEASE_SECONDS, 480,
                                "the lease does not cover the act's own calls")
        self.assertEqual(writer.held, 0, "the lease was not released")
        self.assertEqual(len(writer.asked), 1,
                         "the act took a second lease: %s" % (writer.asked,))


class Renamed(unittest.TestCase):
    """r23 (1): a rename names **two** paths, and the old one is in the diff."""

    class OneRename:
        """GitHub's documented shape: one entry, `previous_filename` the old path."""

        def __init__(self, inner, old=".github/workflows/ci.yml",
                     new="pipelines/old.yml", many=0):
            self.inner = inner
            self.old, self.new, self.many = old, new, many

        def __call__(self, method, url, headers, payload):
            if "/compare/" in url:
                files = [{"filename": "src/f%04d.py" % number}
                         for number in range(self.many)]
                files.append({"status": "renamed", "filename": self.new,
                              "previous_filename": self.old})
                return double.Answer(200, {"files": files})
            if "/pulls/" in url and "/files" in url:
                hit = re.search(r"[?&]page=(\d+)", url)
                page = int(hit.group(1)) if hit else 1
                rows = [{"filename": "src/f%04d.py" % number}
                        for number in range((page - 1) * 100, min(
                            page * 100, self.many))]
                if page == 1:
                    rows.append({"status": "renamed", "filename": self.new,
                                 "previous_filename": self.old})
                links = (("Link", '<https://api.github.com/repos/example/repo/'
                          'pulls/1/files?per_page=100&page=%d>; rel="next"'
                          % (page + 1)),) if page * 100 < self.many else ()
                return double.Answer(200, rows, links)
            return self.inner(method, url, headers, payload)

    def test_a_rename_states_both_paths(self):
        world = World(self, "github")
        host = world.make_host(transport=self.OneRename(
            double.github(world.state)))
        got = host.changed_paths(BASE, HEAD)
        self.assertEqual(got, (".github/workflows/ci.yml", "pipelines/old.yml"),
                         "the old path of a rename is not in the diff")

    def test_a_rename_at_the_cap_states_both_paths_too(self):
        world = World(self, "github")
        host = world.make_host(transport=self.OneRename(
            double.github(world.state), many=300))
        got = host.changed_paths(BASE, HEAD, number=world.number)
        self.assertIn(".github/workflows/ci.yml", got,
                      "the old path of a rename is lost by the files list")
        self.assertIn("pipelines/old.yml", got)
        self.assertEqual(len(got), 302, len(got))

    def test_the_governor_s_own_diff_names_the_old_t3_path(self):
        """`decision.from_host`'s diff -> the evaluator's T3 rule: a renamed
        pipeline file needs the owner's ruling, and is named."""
        import decision
        import bar_evaluator as evaluator
        world = World(self, "github")
        host = world.make_host(transport=self.OneRename(
            double.github(world.state)))
        pr = host.pr_state(world.number)
        diff = decision.from_host(host, pr)["diff"](BASE, HEAD)
        self.assertIn(".github/workflows/ci.yml", diff, diff)
        unruled = evaluator._ruled(list(diff), ())
        self.assertIn(".github/workflows/ci.yml", unruled,
                      "the renamed pipeline file needs no owner's ruling: %s"
                      % (unruled,))
        self.assertIn("T3", str(evaluator.tier_of(
            list(diff), "T1", {"T3": [".github/workflows/"]})).upper(),
                      "the renamed pipeline file is not a T3 path")


class MovedAfterTheList(unittest.TestCase):
    """r23 (2): the head is read again after the request's own files list."""

    def test_a_head_that_moves_under_the_files_list_is_refused(self):
        world = World(self, "github")
        names = ["src/f%04d.py" % number for number in range(301)]
        host = world.make_host(transport=Narrow(double.github(world.state),
                                                names))
        moved = "c" * 40
        original = host.pr_state

        def pr_state(number):
            import dataclasses
            view = original(number)
            return dataclasses.replace(view, head_sha=moved)

        host.pr_state = pr_state
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            host.changed_paths(BASE, HEAD, number=world.number)
        self.assertEqual(caught.exception.code, ifc.HEAD_MOVED,
                         caught.exception)


class Losing(unittest.TestCase):
    """r23 (3): a lease lost in the middle stops the act."""

    def test_a_write_with_no_live_lease_is_not_made(self):
        world = World(self, "github")
        original = world.host.pr_state

        def expire_on_the_read(number):
            # the act's clock moves past the lease's end while it is in flight,
            # before the write
            world.writer._clock = lambda: time.time() + 10 ** 6
            return original(number)

        world.host.pr_state = expire_on_the_read
        one = world.approve()
        self.assertNotEqual(one.state, "approved", one.as_dict())
        self.assertEqual(world.runs(), [],
                         "a write with no live lease reached the host")
        self.assertEqual(world.rows(), [],
                         "an act with no live lease wrote a row: %s"
                         % (world.rows(),))


class Lapsed(unittest.TestCase):
    """r24: a lease that ends between the host's answer and the landing says what
    is known -- the write was sent and is not confirmed; the next sweep reads it
    back -- and the row stays in doubt. Never "nothing is sent" on that path."""

    def test_a_lease_lost_after_the_answer_says_the_write_was_sent(self):
        for name in ("approve", "withdraw", "findings"):
            with self.subTest(call=name):
                world = World(self, "github")
                if name == "withdraw":
                    world.approve()          # something to withdraw
                original = getattr(world.host,
                                   "approve" if name == "approve"
                                   else "revoke_approval"
                                   if name == "withdraw" else "post_check")

                def expire_after(*args):
                    answer = original(*args)
                    # the lease ends once the host has answered
                    world.writer._clock = lambda: time.time() + 10 ** 6
                    return answer

                setattr(world.host, "approve" if name == "approve"
                        else "revoke_approval" if name == "withdraw"
                        else "post_check", expire_after)
                if name == "approve":
                    one = world.approve()
                elif name == "withdraw":
                    one = world.withdraw()
                else:
                    one = approval.post_findings(
                        world.gated(), world.host.pr_state(world.number),
                        ["F1: one finding"], writer=world.writer, settle=30)
                self.assertNotEqual(one.state, "approved", one.as_dict())
                said = " ".join(str(getattr(reason, "detail", ""))
                                for reason in one.reasons).lower()
                self.assertIn("sent and is not confirmed", said,
                              "the act does not say the write went out: %s"
                              % (one.as_dict(),))
                self.assertNotIn("nothing is sent", said, one.as_dict())
                if one.key:
                    rows = [row for row in world.rows() if row["key"] == one.key]
                    if rows:
                        self.assertEqual(rows[-1]["state"], "OUTCOME_UNKNOWN",
                                         rows[-1])


class Names(unittest.TestCase):
    """r23 (9): only a lease failure is called a lease failure."""

    def test_a_failure_that_is_not_a_lease_is_named_as_itself(self):
        import remote_writes
        lease = approval._act_refusal(
            remote_writes.RemoteWriteRefused("send", ifc.LEASE_NOT_HELD, "x"))
        self.assertIn("lease", lease.detail.lower(), lease)
        other = approval._act_refusal(ValueError("boom"))
        self.assertNotIn("lease was not taken", other.detail.lower(), other)
        self.assertIn("boom", other.detail, other)


class TheOneText(unittest.TestCase):
    """`approval.fact`: one text, one hash, minted here and rebuilt there."""

    def test_the_intent_hash_is_the_fact_hash(self):
        world = World(self, "github")
        one = world.approve()
        self.assertEqual(one.state, "approved", one.as_dict())
        stored = world.rows()[0]
        self.assertEqual(stored["body_hash"],
                         approval.fact_hash(world.number, HEAD,
                                            approval.APPROVED))
        self.assertEqual(remote_writes.body_hash(
                             approval.fact(world.number, HEAD,
                                           approval.APPROVED)),
                         approval.fact_hash(world.number, HEAD,
                                            approval.APPROVED))

    def test_the_key_grammar_parses_every_act_the_bar_mints(self):
        base = approval.key_for(7, HEAD)
        withdraw = approval.revoke_key_for(7, HEAD)
        self.assertEqual(approval.parse_key(base),
                         approval.Key(7, HEAD, approval.APPROVED, 1))
        self.assertEqual(approval.parse_key(base + ":3"),
                         approval.Key(7, HEAD, approval.APPROVED, 3))
        self.assertEqual(approval.parse_key(withdraw + ":2"),
                         approval.Key(7, HEAD, approval.WITHDRAWN, 2))
        self.assertIsNone(approval.parse_key(base[:-1]))
        self.assertIsNone(approval.parse_key("bvh:bar-approve:findings:7:%s"
                                             % HEAD))
        self.assertEqual(approval.fact(7, HEAD, approval.WITHDRAWN),
                         "pull request 7 at head %s: withdrawn" % HEAD)


class Confirmed(unittest.TestCase):
    """(a) and (b): the approval and its withdrawal end CONFIRMED, both hosts."""

    def test_an_approval_ends_confirmed_on_every_host(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                one = world.approve()
                self.assertEqual(one.state, "approved", one.as_dict())
                rows = world.rows()
                self.assertEqual(len(rows), 1, rows)
                self.assertEqual(rows[0]["state"], "CONFIRMED", rows)
                self.assertEqual(rows[0]["outcome"], "LANDED", rows)
                if dialect == "bitbucket":
                    self.assertEqual(len(world.approvals()), 1,
                                     world.state.reviews)
                else:
                    self.assertEqual([one["name"] for one in world.runs()],
                                     [double.GOVERNOR_CHECK], world.runs())

    def test_a_withdrawal_ends_confirmed_on_every_host(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                world.approve()
                two = world.withdraw()
                self.assertEqual(two.state, "revoked", two.as_dict())
                rows = world.rows()
                self.assertEqual(len(rows), 2, rows)
                self.assertEqual([one["state"] for one in rows],
                                 ["CONFIRMED", "CONFIRMED"], rows)
                self.assertEqual(approval.parse_key(rows[1]["key"]).state,
                                 approval.WITHDRAWN, rows)
                if dialect == "bitbucket":
                    self.assertEqual(world.approvals(), [],
                                     "the platform still shows our approval")
                else:
                    last = world.runs()[-1]
                    self.assertEqual(last["conclusion"], "failure", last)


class ThreeActs(unittest.TestCase):
    """(c) rule 4: the latest state decides; a repeat of each sends nothing."""

    def test_approve_withdraw_approve_are_three_writes_on_every_host(self):
        for dialect in ("github", "bitbucket"):
            with self.subTest(dialect=dialect):
                world = World(self, dialect)
                first = world.approve()
                again = world.approve()
                withdrawn = world.withdraw()
                withdrawn_again = world.withdraw()
                second = world.approve()
                twice = world.approve()
                self.assertEqual([one.state for one in (first, again, withdrawn,
                                                        withdrawn_again, second,
                                                        twice)],
                                 ["approved", "already", "revoked", "revoked",
                                  "approved", "already"],
                                 [one.as_dict() for one in
                                  (first, again, withdrawn, withdrawn_again,
                                   second, twice)])
                rows = world.rows()
                self.assertEqual(len(rows), 3, rows)
                self.assertEqual(len({one["key"] for one in rows}), 3, rows)
                self.assertEqual([one["state"] for one in rows],
                                 ["CONFIRMED"] * 3, rows)
                if dialect == "bitbucket":
                    self.assertEqual(len(world.approvals()), 1,
                                     world.state.reviews)
                else:
                    self.assertEqual(len(world.runs()), 3, world.runs())


class NotOurs(unittest.TestCase):
    """(d) another App, another commit, another conclusion: no confirm."""

    def test_another_apps_run_at_the_head_does_not_confirm(self):
        world = World(self, "github")
        world.state.posting_app = double.OTHER_APP
        one = world.approve()
        self.assertNotEqual(one.state, "approved", one.as_dict())
        rows = world.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertNotEqual(rows[0]["state"], "CONFIRMED",
                            "another App's run confirmed our write")

    def test_a_run_on_another_commit_does_not_answer_for_this_head(self):
        world = World(self, "github")
        key = approval.key_for(world.number, HEAD) + ":1"
        post_run(world.state, BASE, "the bar approved %s" % key)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            world.host.lookup_by_key(key)
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING,
                         caught.exception)

    def test_a_run_of_ours_with_no_conclusion_is_not_yet(self):
        """r17 (3): a run that has not concluded is `adapter_unknown`, not absent.

        `key_lookup_missing` means "no such object"; a run of ours at the head,
        carrying the key, that has not concluded is an object whose answer is not
        ready. Read as absent, the settle would doubt and then declare NOT_FOUND
        ("may be written again") for a check that is already there.
        """
        for status, conclusion in (("completed", ""), ("in_progress", "")):
            with self.subTest(status=status):
                world = World(self, "github")
                key = approval.key_for(world.number, HEAD) + ":1"
                post_run(world.state, HEAD, "the bar approved %s" % key,
                         conclusion=conclusion, status=status)
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    world.host.lookup_by_key(key)
                self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                                 caught.exception)
                self.assertIn("not yet", str(caught.exception.detail).lower(),
                              caught.exception.detail)

    def test_a_conclusion_that_is_neither_is_no_verdict(self):
        world = World(self, "github")
        key = approval.key_for(world.number, HEAD) + ":1"
        post_run(world.state, HEAD, "the bar approved %s" % key,
                 conclusion="neutral")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            world.host.lookup_by_key(key)
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)

    def test_a_run_that_carries_only_the_earlier_occasion_is_not_this_act(self):
        world = World(self, "github")
        key = approval.key_for(world.number, HEAD)
        post_run(world.state, HEAD, "the bar approved %s:10" % key)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            world.host.lookup_by_key(key + ":1")
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING,
                         "the tenth act's run answered for the first")

    def test_an_incomplete_bitbucket_read_is_not_a_withdrawal(self):
        world = World(self, "bitbucket")
        world.approve()
        inner = double.bitbucket(world.state)
        blind = world.make_host(transport=DropField(
            inner, "/pullrequests/%d" % world.number, "participants"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            blind.lookup_by_key(approval.revoke_key_for(world.number, HEAD)
                                + ":1")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN,
                         caught.exception)

    def test_an_approval_that_still_stands_is_not_a_withdrawal(self):
        world = World(self, "bitbucket")
        world.approve()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            world.host.lookup_by_key(approval.revoke_key_for(world.number, HEAD)
                                     + ":1")
        self.assertEqual(caught.exception.code, ifc.KEY_LOOKUP_MISSING)
        self.assertEqual(len(world.approvals()), 1)


class Killed(unittest.TestCase):
    """(e) killed inside the write: the next run confirms it, and sends once."""

    def test_the_next_run_settles_the_approval_confirmed_with_one_send(self):
        world = World(self, "github")
        original = world.host.approve
        entered = []

        def killed(number, head, key):
            entered.append(head)
            original(number, head, key)          # the object lands ...
            raise KeyboardInterrupt("killed before the answer")  # ... nobody reads it

        world.host.approve = killed
        with self.assertRaises(KeyboardInterrupt):
            world.approve()
        world.host.approve = original
        self.assertEqual(len(entered), 1, "the write was not entered")
        self.assertEqual(len(world.runs()), 1, world.runs())
        rows = world.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["state"], "OUTCOME_UNKNOWN", rows)

        # the next run: a fresh writer and host over the same store and platform
        later = World(self, "github", state=world.state, db=world.db)
        outcomes = later.writer.reconcile(later.gated())
        self.assertEqual(len(outcomes), 1, outcomes)
        rows = later.rows()
        self.assertEqual(rows[0]["state"], "CONFIRMED", rows)
        self.assertEqual(rows[0]["outcome"], "LANDED", rows)
        self.assertEqual(len(entered), 1, "the settle entered the write again")
        self.assertEqual(len(later.runs()), 1,
                         "the settle wrote the approval a second time")


if __name__ == "__main__":
    unittest.main()
