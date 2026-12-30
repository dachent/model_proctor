#!/usr/bin/env python3
"""The ten code-host findings an outside reader broke, each as one behaviour.

Every case is driven over the recorded platform (`platform_double`), and each
one states a shape the real services send and the double now can: a `Link`
header on a wrapped listing, a shortened commit hash on a pull request, a
refused `DELETE`, an instant with fractional seconds or an offset, a diff wider
than the compare answer's page, statuses newest-first from two creators, and a
restriction that names an account by its stable id beside its nickname.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_hosts_neon.py" -v
"""
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote, urlparse

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import approval  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double as double  # noqa: E402
import remote_writes  # noqa: E402

REPO = double.REPO
BASE = double.BASE_BRANCH
BASE_SHA = double.BASE_SHA
HEAD = double.HEAD_SHA
THIRD = "c" * 40
APP = double.APP
FINDINGS = approval.FINDINGS_CHECK


def gh(state, principal=APP, owner=""):
    return hosts.GitHubHost(double.github(state), REPO, principal=principal,
                            owner=owner)


def bb(state, principal="acc-gov", owner=""):
    return hosts.BitbucketHost(double.bitbucket(state), REPO,
                               principal=principal, owner=owner)


def a_pr(state, head=HEAD):
    """One open pull request whose head is `head`, as a fixture states it."""
    state.branches["feature"] = head
    return state.add_pr("feature", BASE, "a change", "the words")


def a_commit(state, sha=THIRD):
    state.commits[sha] = {"tree": "tree-" + sha[0], "message": "another",
                          "parents": [BASE_SHA]}
    state.trees["tree-" + sha[0]] = {"README.md": "blob-head"}


def key(number=1, head=HEAD, withdrawn=False):
    return ("bvh:bar-approve-revoke:%d:%s" if withdrawn
            else "bvh:bar-approve:%d:%s") % (number, head)


def findings_key(number=1, head=HEAD):
    return "bvh:bar-approve:findings:%d:%s" % (number, head)


class LinkPaging(unittest.TestCase):
    """Finding 1: a wrapped listing's next page is named in the `Link` header."""

    def test_a_withdrawal_on_page_two_is_read_at_the_pull_request(self):
        state = double.platform()
        a_pr(state)
        state.checks[HEAD] = [
            {"id": 900 + one, "name": hosts.CHECK_NAME, "head_sha": HEAD,
             "status": "completed",
             "conclusion": "success" if one < 100 else "failure",
             "output": {"summary": "the bar at %d" % one},
             "app": {"slug": APP},
             "started_at": "2026-12-27T10:%02d:%02dZ" % (one // 60, one % 60)}
            for one in range(101)]
        self.assertEqual(gh(state).pr_state(1).approvals, ())

    def test_a_listing_that_states_more_than_was_read_is_not_all_shown(self):
        state = double.platform()
        a_pr(state)
        state.runs = {}
        for one in range(101):
            state.runs["run-%03d" % one] = {
                "sha": HEAD, "status": "completed", "conclusion": "success",
                "started_at": "2026-12-27T10:%02d:%02dZ" % (one // 60, one % 60),
                "jobs": []}

        def no_link(transport):
            def call(method, url, headers, payload):
                answer = transport(method, url, headers, payload)
                return double.Answer(answer.status, answer.body)
            return call

        host = hosts.GitHubHost(no_link(double.github(state)), REPO,
                                principal=APP)
        with self.assertRaises(hosts.NotAllShown):
            host.runs_for_commit(REPO, HEAD)

    def test_every_run_of_a_head_is_read(self):
        state = double.platform()
        a_pr(state)
        state.runs = {}
        for one in range(101):
            state.runs["run-%03d" % one] = {
                "sha": HEAD, "status": "completed", "conclusion": "success",
                "started_at": "2026-12-27T10:%02d:%02dZ" % (one // 60, one % 60),
                "jobs": []}
        self.assertEqual(len(gh(state).runs_for_commit(REPO, HEAD)), 101)

    def test_every_job_of_a_run_is_read(self):
        state = double.platform()
        state.runs[double.RUN_ONE]["jobs"] = [
            {"name": "job-%03d" % one, "conclusion": "success"}
            for one in range(101)]
        self.assertEqual(len(gh(state).read_run(double.RUN_ONE).jobs), 101)


class KeyHeadWins(unittest.TestCase):
    """Finding 3: the head in the key wins over what the process remembers."""

    def test_a_withdrawal_lands_on_the_head_its_key_names(self):
        state = double.platform()
        a_pr(state)
        a_commit(state)
        host = gh(state)
        host.approve(1, HEAD, key(head=HEAD))
        state.prs[1] = dict(state.prs[1], head=THIRD)
        host.approve(1, THIRD, key(head=THIRD))
        host.revoke_approval(1, key(head=HEAD, withdrawn=True))
        landed = [one for one in state.checks.get(HEAD, [])
                  if one["conclusion"] == "failure"]
        self.assertEqual(len(landed), 1, "the withdrawal is not on its own head")
        self.assertIn(key(head=HEAD, withdrawn=True),
                      landed[0]["output"]["summary"])
        self.assertIsNone(host._our_check_at(HEAD))
        self.assertIsNotNone(host._our_check_at(THIRD))


class WithdrawalProof(unittest.TestCase):
    """Finding 5: a withdrawal needs our own withdrawn status with this key."""

    def test_absence_alone_is_not_a_withdrawal(self):
        state = double.platform()
        a_pr(state)
        with self.assertRaises(ifc.InterfaceRefused):
            bb(state).lookup_by_key(key(withdrawn=True))

    def test_our_status_beside_the_absent_approval_is_the_withdrawal(self):
        state = double.platform()
        a_pr(state)
        host = bb(state)
        host.approve(1, HEAD, key())
        host.revoke_approval(1, key(withdrawn=True))
        found = host.lookup_by_key(key(withdrawn=True))
        self.assertEqual(found.body_hash,
                         approval.fact_hash(1, HEAD, approval.WITHDRAWN))

    def test_an_old_head_is_never_deleted_off_a_newer_approval(self):
        """Finding 5's scene, on the caller that now makes the decision (S3-N7).

        The host weighs no heads and reads no ledger: the DELETE is always made,
        and the caller that holds the approval's row says "keep". Here that
        caller is `approval.revoke`: the withdrawal for the old head ends the
        approval given there, a later act approves the new head, and a stale
        withdrawal for the old head answers `superseded` -- nothing is deleted
        (`test_bar_approval_hosts.PushInWindow` holds the same scene from the
        approval's side).
        """
        import refusal
        import test_bar_approval_hosts as hosted
        state = double.platform()
        a_pr(state, BASE_SHA)
        world = hosted.World(self, "bitbucket", state=state)
        self.assertEqual(world.approve().state, "approved")
        self.assertTrue(world.approvals(), "the first approval never landed")
        state.prs[world.number] = dict(state.prs[world.number], head=HEAD)
        state.branches["feature"] = HEAD
        gone = approval.revoke(world.gated(), world.number, BASE_SHA,
                               reason=refusal.make("base_moved", world.number,
                                                   "the head moved"),
                               writer=world.writer, settle=30)
        self.assertEqual(gone.state, "revoked", gone.as_dict())
        self.assertEqual(world.approvals(), [], world.approvals())
        later = world.approve()                      # a newer act, at HEAD
        self.assertEqual(later.state, "approved", later.as_dict())
        again = approval.revoke(world.gated(), world.number, BASE_SHA,
                                reason=refusal.make("base_moved", world.number,
                                                    "the old head, again"),
                                writer=world.writer, settle=30)
        self.assertEqual(again.state, "superseded", again.as_dict())
        self.assertTrue([one for one in state.reviews[1]
                         if one["state"] == "APPROVED"],
                        "a withdrawal for an old head took a newer approval")

    def test_a_refused_delete_is_not_a_withdrawal(self):
        state = double.platform()
        state.delete_status = 500
        a_pr(state)
        host = bb(state)
        host.approve(1, HEAD, key())
        with self.assertRaises(ifc.InterfaceRefused):
            host.revoke_approval(1, key(withdrawn=True))
        self.assertTrue([one for one in state.reviews[1]
                         if one["state"] == "APPROVED"],
                        "a refused DELETE ended the approval")


class ShortHashes(unittest.TestCase):
    """Finding 6: a shortened stated head is read as the commit it names."""

    def test_a_short_stated_head_is_read_in_full(self):
        state = double.platform()
        state.short_hashes = True
        a_pr(state)
        self.assertEqual(bb(state).pr_state(1).head_sha, HEAD)

    def test_an_approval_at_a_short_stated_head_is_taken(self):
        state = double.platform()
        state.short_hashes = True
        a_pr(state)
        host = bb(state)
        head = host.pr_state(1).head_sha
        self.assertIsNotNone(approval.parse_key(approval.key_for(1, head)))
        host.approve(1, head, approval.key_for(1, head))
        self.assertIn("acc-gov", host.pr_state(1).approvals)


class FindingsPair(unittest.TestCase):
    """Finding 7c/7e: the list and the status pointing at it are one object."""

    def setUp(self):
        self.state = double.platform()
        a_pr(self.state)
        self.host = bb(self.state)
        self.text = "F1 the finding " * 40
        self.key = findings_key()
        self.host.post_check(HEAD, FINDINGS, "success", self.text, self.key)
        self.assertEqual(len(self.state.commit_comments[HEAD]), 1)
        self.assertEqual(len(self.state.statuses[HEAD]), 1)

    def test_the_whole_list_is_found_while_both_parts_stand(self):
        found = self.host.lookup_by_key(self.key)
        self.assertEqual(found.body_hash,
                         remote_writes.body_hash(hosts._keyed(self.text,
                                                              self.key)))

    def test_a_deleted_list_is_written_again_without_a_second_comment(self):
        self.state.commit_comments[HEAD] = []
        with self.assertRaises(ifc.InterfaceRefused):
            self.host.lookup_by_key(self.key)
        self.host.post_check(HEAD, FINDINGS, "success", self.text, self.key)
        self.assertEqual(len(self.state.commit_comments[HEAD]), 1)
        self.assertEqual(len(self.state.statuses[HEAD]), 1)

    def test_a_missing_pointer_is_written_again(self):
        self.state.statuses[HEAD] = []
        with self.assertRaises(ifc.InterfaceRefused):
            self.host.lookup_by_key(self.key)
        self.host.post_check(HEAD, FINDINGS, "success", self.text, self.key)
        self.assertEqual(len(self.state.commit_comments[HEAD]), 1)
        self.assertEqual(len(self.state.statuses[HEAD]), 1)


class TimesAsTimes(unittest.TestCase):
    """Finding 10: two words for one instant compare as times; ids as numbers."""

    def _withdraw(self, stamps):
        state = double.platform()
        a_pr(state)
        state.stamps = list(stamps)
        host = gh(state)
        host.approve(1, HEAD, key())
        host.revoke_approval(1, key(withdrawn=True))
        return host

    def test_fractional_seconds_do_not_put_the_withdrawal_first(self):
        host = self._withdraw(["2026-12-27T10:00:00Z",
                               "2026-12-27T10:00:00.500Z"])
        self.assertEqual(host.pr_state(1).approvals, ())

    def test_an_offset_stamp_is_the_time_it_states(self):
        host = self._withdraw(["2026-12-27T10:00:00Z",
                               "2026-12-27T05:00:05-05:00"])
        self.assertEqual(host.pr_state(1).approvals, ())

    def test_ids_compare_as_numbers(self):
        """An id is a number, never text ('9' > '10' read as text).

        The listing that picks one object ranks by it; a *keyed* look-up that
        finds two objects is doubt by name (r20 (9), and
        `test_bar_approval_hosts.Doubles` shows it), so the ranking is asserted
        here on the objects themselves.
        """
        rows = [{"id": 9, "started_at": "2026-12-27T10:00:00Z"},
                {"id": 10, "started_at": "2026-12-27T10:00:00Z"}]
        latest = hosts._latest(rows, call="test", what="a run")
        self.assertEqual(latest["id"], 10, latest)


class NewestFirst(unittest.TestCase):
    """Finding 14: the platform's order, and an App's check is never covered."""

    def test_a_newer_status_is_not_overwritten_by_an_older_one(self):
        state = double.platform()
        state.checks[HEAD] = [{"id": 900, "name": hosts.CHECK_NAME,
                               "head_sha": HEAD, "status": "completed",
                               "conclusion": "success",
                               "app": {"slug": APP},
                               "started_at": "2026-12-27T10:00:00Z"}]
        # stored oldest first; the platform answers newest first
        state.statuses[HEAD] = [
            {"context": hosts.CHECK_NAME, "state": "failure",
             "creator": {"id": 999}},
            {"context": "ci", "state": "failure", "creator": {"id": 1}},
            {"context": "ci", "state": "success", "creator": {"id": 999}}]
        authors = gh(state).check_authors(HEAD)
        self.assertEqual(authors["ci"], "gh:999")
        self.assertEqual(authors[hosts.CHECK_NAME], "gh-app:%s" % APP)


class WideCompare(unittest.TestCase):
    """Finding 16: GitHub's compare stops at 300 files and states no count."""

    def test_three_hundred_files_is_not_all_shown(self):
        state = double.platform()
        state.compare_files = ["f%03d.py" % one for one in range(300)]
        with self.assertRaises(hosts.NotAllShown):
            gh(state).changed_paths(BASE_SHA, HEAD)

    def test_a_diff_below_the_cap_is_the_whole_list(self):
        state = double.platform()
        state.compare_files = ["f%03d.py" % one for one in range(299)]
        self.assertEqual(len(gh(state).changed_paths(BASE_SHA, HEAD)), 299)


class StableNamesForSettings(unittest.TestCase):
    """Finding 17: the owner is matched by stable id, before any nickname."""

    def test_the_owner_is_matched_by_stable_id(self):
        state = double.platform()
        state.owner = "acc-owner-stable"
        settings = {one.name: one
                    for one in bb(state, owner="acc-owner-stable").read_settings(BASE)}
        self.assertEqual(settings["owner_only_merge"].state, "present")


if __name__ == "__main__":
    unittest.main()
