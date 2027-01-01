#!/usr/bin/env python3
"""S4-O47 AK-2: one merge grant per act, a restore makes a new act, and GO is no merge.

The review's AK-2 on `step/S4-O35`:

  (a) a second `GRANT MERGE` for the same pull request and head crashed
      `activate_grant` (`state_to="consumed"` is not a grant state);
  (b) after `backup` + `restore` + `accept-restore` a brand-new `GRANT MERGE`
      comment was refused `grant_consumed`, and `WITHDRAW GRANT MERGE` on a
      restore-held (`OUTCOME_UNKNOWN`) grant was refused `grant_missing`;
  (c) `GO <KEY>` on a pull request into `main` minted an active `action="merge"`
      grant with no head, no base check and no expiry.

The lead's rule: a new `GRANT MERGE` for the same pull request and head replaces
the unspent older one by the register's own legal transition; after a restore it
is a new act of its own; and only `GRANT MERGE` makes a merge grant -- GO never
does. Every node runs the real `Governor.tick()`.

Run: python -m unittest test_s4_o47_merge_grants -v
"""
import hashlib
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"
CODE_OWNER = "acct-code-owner"
BASE = adapter_doubles.BASE_REF
HEAD_REF = "step/s7a/lane-a"
REPO = "org/name"


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", owner=OWNER)
        body["code"] = dict(body["code"], host="bitbucket", repo=REPO,
                            owner=CODE_OWNER)
        return body

    def build(self, base=BASE, **over):
        over.setdefault("project", self.project())
        over.setdefault("fake_tracker", str(self.roots.tmp / "tracker.json"))
        # a tick posts the anchor (LED-1/2), so a restore has a withheld post to
        # accept: the store and the tracker's chain are compared by that post
        over.setdefault("anchor_issue", TICKET)
        over.setdefault("anchor_author", MINE)
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        host = governor._raw_code_host
        host.identity = lambda *args, **kwargs: MINE
        host.refs[base] = adapter_doubles.BASE_SHA
        host.refs[HEAD_REF] = adapter_doubles.HEAD_SHA
        self.number = host.open_pr(HEAD_REF, base, "a step PR", "body",
                                   "bvh:pr:1")
        view = host.pr_state(self.number)
        self.head = view.head_sha
        conn = governor.store().connection()
        if conn.execute("SELECT 1 FROM events WHERE id=?",
                        ("done_ask:%s:1" % TICKET,)).fetchone() is None:
            governor.store().append(conn, ifc.Event(
                event_id="done_ask:%s:1" % TICKET, kind="decision",
                entity_type="done_ask", entity_id=TICKET,
                at="2026-12-31T00:00:00",
                payload={"state": "open", "ticket": TICKET,
                         "lane": "s7a/lane-a", "repo": REPO, "pr": self.number,
                         "acceptance_hash": hashlib.sha256(
                             b"the body").hexdigest(),
                         "at": "2026-12-31T00:00:00"}), 0)
        conn.commit()
        return governor

    @staticmethod
    def future(hours):
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def after_now():
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def comment(self, governor, body, comment_id, author=CODE_OWNER, at=None):
        host = governor._raw_code_host
        host.comments.setdefault(self.number, []).append(
            ifc.Comment(str(comment_id), author, at or self.after_now(),
                        body=body, key=str(self.number)))
        return "bitbucket:comment:%s" % (comment_id,)

    def grants(self, governor):
        return [dict(row) for row in governor.store().connection().execute(
            "SELECT id, scope, state, source_id, expires_at, consumed_at, "
            "action_id FROM grants ORDER BY rowid")]

    def refused_codes(self, report):
        return [one.get("code") for one in report.owner.get("refused") or ()]

    def line(self, head=None, until=None, number=None):
        return "GRANT MERGE #%s %s UNTIL %s" % (
            self.number if number is None else number,
            self.head if head is None else head,
            self.future(10) if until is None else until)


class Reissue(Base):
    """AK-2(a): a new grant of the same pull request and head replaces the older."""

    def test_a_second_grant_merge_replaces_the_unspent_one(self):
        governor = self.build()
        self.comment(governor, self.line(), "9101")
        self.tick(governor)
        first = self.grants(governor)
        self.assertEqual(len(first), 1, first)
        self.comment(governor, self.line(until=self.future(20)), "9102")
        report = self.tick(governor)
        rows = self.grants(governor)
        self.assertEqual(len(rows), 2, (rows, report.owner))
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(by_id["grant-9102-1"]["state"], "active", rows)
        self.assertIsNotNone(by_id["grant-9101-1"]["consumed_at"],
                             "the older unspent grant stood beside the new one")
        self.assertEqual(by_id["grant-9101-1"]["action_id"],
                         "replaced:grant-9102-1", rows)
        self.assertEqual(self.refused_codes(report), [], report.owner)


class Restore(Base):
    """AK-2(b): after a restore a new GRANT MERGE is a new act of its own."""

    def accept(self, restored):
        """Post the anchor beside the restore, then accept it (the store closed)."""
        import anchor as anchor_module
        import ops
        posted = anchor_module.post(restored.store(), restored.tracker,
                                    TICKET, at=self.future(1),
                                    author=MINE, leases=restored.leases())
        self.assertEqual(posted.state, "withheld", posted)
        restored.close()
        ops.accept_restore(self.roots.state, actor="the-owner",
                           reason="the restored history is known",
                           db_path=self.roots.db, now=self.future(1)[:-1])

    def test_a_new_grant_after_the_restore_is_a_new_act(self):
        governor = self.build()
        self.comment(governor, self.line(), "9800")
        self.tick(governor)
        self.assertEqual(self.grants(governor)[0]["state"], "active")
        dest = self.roots.tmp / "backups" / "merge.db"
        import backup
        backup.take(governor.store(), dest)
        governor.close()
        self.conn.close()
        backup.restore(dest, self.roots.db, replace=True,
                       drill_id="drill-o47")
        self.conn = self.roots.store(create=False)
        restored = self.build(fake_tracker=str(self.roots.tmp / "tracker-restored.json"))
        self.accept(restored)
        after = self.build(fake_tracker=str(self.roots.tmp / "tracker-restored.json"))
        held = self.grants(after)
        self.assertEqual([row["state"] for row in held], ["OUTCOME_UNKNOWN"],
                         held)
        self.comment(after, self.line(), "9801")
        report = self.tick(after)
        rows = self.grants(after)
        states = {row["id"]: row["state"] for row in rows}
        self.assertEqual(states.get("grant-9801-1"), "active",
                         (rows, report.owner))
        self.assertNotIn("grant_consumed", self.refused_codes(report),
                         report.owner)

    def test_withdraw_ends_a_restore_held_grant(self):
        governor = self.build()
        self.comment(governor, self.line(), "9900")
        self.tick(governor)
        dest = self.roots.tmp / "backups" / "merge2.db"
        import backup
        backup.take(governor.store(), dest)
        governor.close()
        self.conn.close()
        backup.restore(dest, self.roots.db, replace=True,
                       drill_id="drill-o47b")
        self.conn = self.roots.store(create=False)
        restored = self.build(fake_tracker=str(self.roots.tmp / "tracker-restored.json"))
        self.accept(restored)
        after = self.build(fake_tracker=str(self.roots.tmp / "tracker-restored.json"))
        self.comment(after, "WITHDRAW GRANT MERGE #%d" % self.number,
                     "9901")
        report = self.tick(after)
        rows = self.grants(after)
        self.assertEqual([row["state"] for row in rows], ["revoked"],
                         (rows, report.owner))
        self.assertNotIn("grant_missing", self.refused_codes(report),
                         report.owner)


class GoIsNoMerge(Base):
    """AK-2(c): GO on a pull request into main makes no merge grant."""

    def test_go_on_a_main_pull_request_mints_no_merge_grant(self):
        governor = self.build(base="main")
        self.comment(governor, "GO %s" % TICKET, "9602")
        report = self.tick(governor)
        self.assertEqual(self.grants(governor), [],
                         "GO minted a grant")
        refused = [one for one in report.owner.get("refused") or ()
                   if str(one.get("comment_id")) == "9602"]
        self.assertTrue(refused, report.owner)
        self.assertEqual(refused[0].get("code"), "act_not_for_this_item",
                         refused[0])


if __name__ == "__main__":
    unittest.main()
