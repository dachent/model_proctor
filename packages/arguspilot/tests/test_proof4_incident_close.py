#!/usr/bin/env python3
"""STO-4#3: the block stays until the owner closes it -- with a record kept.

R11 (plan row STO-4): "an incident stays open and the tainted session's lanes
stay blocked until you close the incident with a record". The shipped route is
the owner channel's: the page ticket's comment, one exact `CLOSE <incident id>`
line, the project's owner account, read by the tick. This node runs real ticks
of the governor and reads the store's own row afterwards: the block is there
before the answer, the row is closed with the **answer's record text** and the
answer's comment id as its source, and the lane starts again.

A close that dropped the record (the store's `close_record` empty) would leave
the incident closed with no record of what closed it, which is what this node
refuses.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_incident_close.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import incidents  # noqa: E402
import incidents_store  # noqa: E402

LANE = "s7a/lane-a"
TICKET = gov_kit.adapter_doubles.TICKET
OWNER = "acct-owner"
INCIDENT = "INC-20261226T000000-aaaa1111"
RECORD = "CLOSE " + INCIDENT


class OwnerRecord(GovCase):
    def _project(self):
        body = dict(gov_kit.PROJECT)
        body["code"] = dict(body["code"], owner=OWNER)
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=OWNER)
        return body

    def _open(self):
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            incidents_store.open_incident(conn, INCIDENT, LANE, TICKET,
                                          ["synthetic_scan"],
                                          at="2026-12-26T00:00:00")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def _answer(self, governor, body, comment_id="c-owner"):
        tracker = governor._raw_tracker
        tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(comment_id, OWNER, "2026-12-26T00:00:00", body=body,
                        key=TICKET))

    def _row(self):
        return incidents_store.incident(self.conn, INCIDENT)

    def test_the_row_stays_open_until_the_owner_answers(self):
        governor = self.governor(project=self._project())
        self._open()
        report = self.tick(governor)
        self.assertEqual(self._row()["status"], "open",
                         "a tick without the owner's answer closed nothing")
        refused = [one for one in report.dispatch.get("refused") or ()
                   if one.get("lane") == LANE]
        self.assertEqual(refused[0].get("code"), "lane_blocked", refused)
        self.assertEqual([one for one in report.dispatch.get("started") or ()
                          if one.get("lane") == LANE], [],
                         "a blocked lane starts nothing")

    def test_the_owner_s_answer_closes_it_with_the_record_kept(self):
        governor = self.governor(project=self._project())
        self._open()
        self.tick(governor)
        self._answer(governor, RECORD)
        report = self.tick(governor)
        row = self._row()
        self.assertEqual(row["status"], "closed", row)
        self.assertEqual(row["close_record"], RECORD,
                         "the store kept the answer's own text as the record: %r"
                         % (row,))
        self.assertEqual(row["close_source_id"], "c-owner", row)
        self.assertEqual(row["close_channel"], incidents.OWNER_CHANNEL_ASSURANCE,
                         row)
        after = self.tick(governor)
        started = [one for one in after.dispatch.get("started") or ()
                   if one.get("lane") == LANE]
        running = [one for one in after.dispatch.get("running") or ()
                   if one.get("lane") == LANE]
        self.assertTrue(started or running,
                        "the lane runs again once the incident is closed: %r"
                        % (report.dispatch,))


if __name__ == "__main__":
    unittest.main()
