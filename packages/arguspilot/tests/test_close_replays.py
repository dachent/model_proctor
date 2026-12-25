#!/usr/bin/env python3
"""S6 P06: the two close replays, refused (CLO-1 row 2; AR1-17).

The recorded close-at-own-merge and AR1-17 families have no fixture in this
repository (R-S2-6 gives the recorded replay families to `S10 P06`); these are
the synthetic seeds this lane makes, of the same event shape, replayed through
`done_ask.replay_close`. A family without its fixture is not measured here and is
not claimed: the two rules are the cell's, and the seeds are invented.

What is proved, and by which test:

  * `Own.test_a_close_after_the_ticket_s_own_merge_is_refused` — the Done that
    carries the ticket's own merge is refused and does not land (the second
    event does not land: the ticket is not DONE), while the owner's own comment
    on the same rows lands.
  * `Own.test_ar1_17_is_refused` — a ledger Done with no pull request is
    `done_without_pr` (AR1-17) and does not land; the twin with an open PR
    lands.
  * `Own.test_a_done_with_no_source_at_the_own_merge_is_the_merge` — the same
    refusal when the merge is implicit (no source of its own on the Done row),
    which is the shape "the merge closed it".
  * `Lines.test_the_refusal_names_the_ticket_and_the_row` — a wrong-shaped row
    (a number for a ticket) is skipped, not a traceback, and the rows after it
    still replay (one bad item does not stop the others).

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import done_ask  # noqa: E402

TICKET = "PROJ-7"
OWNER_COMMENT = "jira:comment:1001"

OPEN = {"type": "pr.open", "ticket": TICKET, "pr": 12,
        "at": "2026-12-20T10:00:00"}
MERGED = {"type": "pr.merge", "ticket": TICKET, "pr": 12,
          "at": "2026-12-20T11:00:00"}
OWN_MERGE = {"type": "ticket.done", "ticket": TICKET, "pr": 12,
             "source": "merge:PR-12", "at": "2026-12-20T11:00:01"}
OWNER_DONE = {"type": "ticket.done", "ticket": TICKET,
              "source": OWNER_COMMENT, "at": "2026-12-20T12:00:00"}
SILENT_DONE = {"type": "ticket.done", "ticket": TICKET, "pr": 12,
               "at": "2026-12-20T11:00:02"}


def codes(result):
    return [one["code"] for one in result["refused"]]


class Own(unittest.TestCase):
    def test_a_close_after_the_ticket_s_own_merge_is_refused(self):
        result = done_ask.replay_close([OPEN, MERGED, OWN_MERGE])
        self.assertEqual(dict(result)["state"], {})
        self.assertEqual(codes(result), [done_ask.CLOSE_AT_OWN_MERGE])
        self.assertEqual(result["refused"][0]["ticket"], TICKET)
        self.assertEqual(result["applied"], [])
        # the clean twin, the same rows with the owner's own comment: it lands
        twin = done_ask.replay_close([OPEN, MERGED, OWNER_DONE])
        self.assertEqual(codes(twin), [])
        self.assertEqual(twin["state"], {TICKET: "DONE"})
        self.assertEqual(len(twin["applied"]), 1)

    def test_a_done_with_no_source_at_the_own_merge_is_the_merge(self):
        result = done_ask.replay_close([OPEN, MERGED, SILENT_DONE])
        self.assertEqual(codes(result), [done_ask.CLOSE_AT_OWN_MERGE])
        self.assertEqual(result["state"], {})

    def test_ar1_17_is_refused(self):
        # a ledger Done with no pull request at all (AR1-17)
        result = done_ask.replay_close([OWNER_DONE])
        self.assertEqual(codes(result), [done_ask.DONE_WITHOUT_PR])
        self.assertEqual(result["state"], {}, "the second event landed")
        twin = done_ask.replay_close([OPEN, OWNER_DONE])
        self.assertEqual(codes(twin), [])
        self.assertEqual(twin["state"], {TICKET: "DONE"})


class Lines(unittest.TestCase):
    def test_a_wrong_shaped_row_is_skipped_and_the_rest_replays(self):
        rows = [{"type": "pr.open", "ticket": 7, "pr": 12},
                {"type": "nothing-the-replay-knows"},
                OPEN, OWNER_DONE]
        result = done_ask.replay_close(rows)
        self.assertEqual(codes(result), [])
        self.assertEqual(result["state"], {TICKET: "DONE"})


if __name__ == "__main__":
    unittest.main()
