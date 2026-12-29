#!/usr/bin/env python3
"""r27: the platform's own body is the hash, and the newest move is the proof.

Two rules of the Jira port, each through what ships:

  * a comment's read-back hash comes from the **platform's** body with this
    adapter's `comment: <ticket>` marker taken off (`comment_text`, the inverse
    of `comment_body`) -- so a comment cut or changed on the platform is not this
    write, and a restarted process reads the same answer (no memory);
  * `moved_by_us` names the ticket's **newest** status change: ours, from the
    state it stood on, to the state meant, not older than the attempt -- an old
    move of ours that was reopened and then closed by somebody else is not ours.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_jira_r27.py" -v
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import _support  # noqa: E402

_support.import_package()
sys.path.insert(0, str(_HERE.parents[2] / "core"))

import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import jira_double  # noqa: E402
import selftest_gate  # noqa: E402
import remote_writes  # noqa: E402

TICKET = "PROJ-1"
BODY = "a page about PROJ-7, written on the page ticket"
KEY = "bvh:r27:1"


class Base(unittest.TestCase):
    def setUp(self):
        saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(self._restore, saved)

    @staticmethod
    def _restore(saved):
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved

    def adapter(self, double=None):
        double = double or jira_double.JiraHttpDouble(
            jira_double.suite_world(), site="acme.atlassian.net")
        return jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"]), double


class ThePlatformsBody(Base):
    """r27 (2): the hash is read off the platform, never out of this process."""

    def test_a_written_comment_hashes_the_bytes_the_writer_hashed(self):
        adapter, _double = self.adapter()
        adapter.comment(TICKET, BODY, KEY)
        found = adapter.lookup_by_key(KEY)
        self.assertEqual(found.body_hash,
                         remote_writes.body_hash(
                             remote_writes.body_with_key(BODY, KEY)))

    def test_a_restarted_adapter_reads_the_same_hash(self):
        first, double = self.adapter()
        first.comment(TICKET, BODY, KEY)
        # a new process: no memory of the write, only the platform
        second, _same = self.adapter(double)
        found = second.lookup_on(TICKET, KEY)
        self.assertEqual(found.body_hash,
                         remote_writes.body_hash(
                             remote_writes.body_with_key(BODY, KEY)))

    def test_a_comment_changed_on_the_platform_is_not_this_write(self):
        adapter, double = self.adapter()
        adapter.comment(TICKET, BODY, KEY)
        rows = [one for one in double._comment_rows.get(TICKET) or []
                if KEY in jira_double.text_of(one["body"])]
        self.assertEqual(len(rows), 1, rows)
        changed = (jira_adapter.comment_body(TICKET, BODY + " and one word more")
                   + "\n" + KEY)
        rows[0]["body"] = jira_double.adf(changed)
        restarted, _same = self.adapter(double)
        found = restarted.lookup_on(TICKET, KEY)
        self.assertNotEqual(
            found.body_hash,
            remote_writes.body_hash(remote_writes.body_with_key(BODY, KEY)),
            "a changed comment counted as the write")

    def test_a_note_passed_whole_keeps_its_own_bytes(self):
        """A caller that passes a ready note hashes that note, marker and all."""
        adapter, _double = self.adapter()
        note = jira_adapter.comment_note(TICKET, BODY)
        adapter.comment(TICKET, note, KEY)
        found = adapter.lookup_by_key(KEY)
        self.assertEqual(found.body_hash,
                         remote_writes.body_hash(
                             remote_writes.body_with_key(note, KEY)))


class TheNewestMove(Base):
    """r27 (3): the history must show THIS move, and no older one will do."""

    BOT = "harness-bot"

    def adapter_with(self, history):
        scene = {"bot": self.BOT,
                 "tickets": {"PROJ-7": {"state": "Done", "history": history}}}
        return jira_adapter.JiraTrackerAdapter(
            transport=jira_adapter.SceneTransport(scene),
            states={"DONE": "Done"}, done_statuses=["Done"])

    @staticmethod
    def row(frm, to, by, at):
        return {"field": "status", "from": frm, "to": to, "by": by, "at_ms": at}

    def test_the_newest_move_by_us_is_the_attempt_s(self):
        adapter = self.adapter_with([
            self.row("In Progress", "Done", self.BOT,
                     "2026-12-28T09:58:00.000+0000")])
        self.assertTrue(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                            "2026-12-28T09:55:00Z"))

    def test_an_older_move_of_ours_is_not_ours(self):
        """Ours at 08:00, reopened, then Done by a person at 10:00."""
        adapter = self.adapter_with([
            self.row("In Progress", "Done", self.BOT,
                     "2026-12-28T08:00:00.000+0000"),
            self.row("Done", "In Progress", "a-person",
                     "2026-12-28T09:00:00.000+0000"),
            self.row("In Progress", "Done", "a-person",
                     "2026-12-28T10:00:00.000+0000")])
        self.assertFalse(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                             "2026-12-28T09:55:00Z"))

    def test_a_move_older_than_the_attempt_is_not_ours(self):
        adapter = self.adapter_with([
            self.row("In Progress", "Done", self.BOT,
                     "2026-12-28T08:00:00.000+0000")])
        self.assertFalse(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                             "2026-12-28T09:55:00Z"))

    def test_a_move_from_another_state_is_not_ours(self):
        adapter = self.adapter_with([
            self.row("To Do", "Done", self.BOT,
                     "2026-12-28T09:58:00.000+0000")])
        self.assertFalse(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                             "2026-12-28T09:55:00Z"))


if __name__ == "__main__":
    unittest.main()
