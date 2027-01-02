#!/usr/bin/env python3
"""S4-O35 W-1: one reader of comment times, in the forms the hosts write.

`owner_channel._moment` parses every time a comment comparison stands on
(`owner_source(after=...)`, `after_restore`). Jira Cloud states
`2026-12-28T00:00:00.000+0000`, GitHub `...Z`, Bitbucket `...+00:00`, and either
may carry microseconds; a stored row is UTC without an offset. The reader is the
adapters' own (`jira_adapter._moment`), always UTC, never a string compare and
never a naive/aware mix.

The node is the shipped command + the real tick: `ops.py condition-met` queues
the act, `Governor.tick()` reads the owner's own `MET` line through
`owner_source` and records the condition. A form the reader cannot place leaves
the ruling open and the request refused, which is the red this file starts on.

Run: python -m unittest test_s4_o35_owner_times -v
"""
import json
import subprocess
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
import jira_adapter  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"
OPS = _PKG / "ops.py"
EVIDENCE = "the 12-06 merge landed"
CONDITION = "when the 12-06 merge lands"


def after_now(shape):
    """A comment moment after every row this fixture writes, in a host's shape."""
    moment = datetime.now(timezone.utc).replace(microsecond=0) \
        + timedelta(hours=1)
    return moment.strftime(shape)


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", owner=OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def build(self, **over):
        over.setdefault("project", self.project())
        over.setdefault("fake_tracker", str(self.roots.tmp / "tracker.json"))
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        return governor

    def own_page(self, governor):
        """A page of the governor's own on another ticket: its account is read."""
        governor.register().place_hold(
            "ticket:PROJ-2", "another wait", "jira:comment:501",
            [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def ruling(self, governor, ruling_id):
        governor.register().record_definitional(ifc.DefinitionalRuling(
            ruling_id, "what does the merge date mean", "the owner's words",
            ("the 12-06 merge", "another day"), CONDITION, "OPEN", None,
            "scripts/measure_example.py", "0" * 64, "0" * 40))

    def comment(self, governor, comment_id, body, at, author=OWNER):
        tracker = governor._raw_tracker
        tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(str(comment_id), author, at, body=body, key=TICKET))
        save = getattr(tracker, "_save", None)
        if save is not None:
            save()
        return "jira:comment:%s" % (comment_id,)

    def submit(self, ruling_id, source):
        done = subprocess.run(
            [sys.executable, str(OPS), "condition-met", "--ruling", ruling_id,
             "--source", source, "--evidence", EVIDENCE, "--ticket", TICKET,
             "--state", str(self.roots.state), "--db", str(self.roots.db),
             "--spool", str(self.roots.spool)],
            capture_output=True, text=True, encoding="utf-8", timeout=600)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def answers(self, governor):
        conn = governor.store().connection()
        out = []
        for row in conn.execute("SELECT verb, state, answer FROM spool_requests "
                                "ORDER BY rowid"):
            try:
                body = json.loads(row["answer"] or "{}")
            except ValueError:
                body = {}
            out.append({"verb": row["verb"], "state": row["state"],
                        "answer": body})
        return out

    def condition(self, governor, ruling_id):
        return governor.store().connection().execute(
            "SELECT condition_met_at, condition_evidence FROM "
            "definitional_rulings WHERE id=?", (ruling_id,)).fetchone()


class RealForms(Base):
    """The four forms the hosts write, through the one reader."""

    def test_every_host_form_of_a_comment_time_settles_the_condition(self):
        shapes = (
            ("DD-JIRA", "%Y-%m-%dT%H:%M:%S.000+0000"),   # Jira Cloud
            ("DD-GITHUB", "%Y-%m-%dT%H:%M:%SZ"),         # GitHub
            ("DD-BITBUCKET", "%Y-%m-%dT%H:%M:%S+00:00"),  # Bitbucket
            ("DD-FRACTION", "%Y-%m-%dT%H:%M:%S.123456+00:00"),
        )
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)                    # the page the owner account stands on
        for ruling_id, _shape in shapes:
            self.ruling(governor, ruling_id)
        for index, (ruling_id, shape) in enumerate(shapes, 1):
            source = self.comment(governor, 5000 + index,
                                  "MET %s: %s" % (ruling_id, EVIDENCE),
                                  after_now(shape))
            self.submit(ruling_id, source)
        self.tick(governor)
        for ruling_id, shape in shapes:
            with self.subTest(shape=shape):
                row = self.condition(governor, ruling_id)
                self.assertTrue(row["condition_met_at"],
                                (shape, self.answers(governor)))
                self.assertEqual(row["condition_evidence"], EVIDENCE)
        refused = [one for one in self.answers(governor)
                   if not one["answer"].get("ok")]
        self.assertEqual(refused, [], refused)

    def test_the_real_jira_adapters_comment_time_is_read(self):
        """The row is Jira's own: `_comment` builds the `at` the thread carries."""
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)
        self.ruling(governor, "DD-REAL")
        row = {"id": "6001", "author": {"accountId": OWNER},
               "created": after_now("%Y-%m-%dT%H:%M:%S.000+0000"),
               "body": {"type": "doc", "content": [
                   {"type": "paragraph", "content": [
                       {"type": "text", "text": "MET DD-REAL: %s" % EVIDENCE}]}]}}
        comment = jira_adapter.JiraTrackerAdapter._comment(row, TICKET)
        tracker = governor._raw_tracker
        tracker.comments.setdefault(TICKET, []).append(comment)
        save = getattr(tracker, "_save", None)
        if save is not None:
            save()
        self.submit("DD-REAL", "jira:comment:6001")
        self.tick(governor)
        answer = self.answers(governor)[-1]["answer"]
        self.assertTrue(answer.get("ok"), answer)
        row = self.condition(governor, "DD-REAL")
        self.assertEqual(row["condition_evidence"], EVIDENCE)


if __name__ == "__main__":
    unittest.main()
