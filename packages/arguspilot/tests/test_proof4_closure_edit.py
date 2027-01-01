#!/usr/bin/env python3
"""CLO-1#4: the edit is made with no governor and no tracker object alive.

R24 (plan row CLO-1): "an acceptance text changed while the governor is down
withdraws the ask at the next start". The record carries the acceptance text's
hash, so a **newly started** governor finds the change on its first tick. The
earlier node changed the text through a tracker object it had just constructed;
this one takes every object out of the way:

  * one governor asks the question and is closed (nothing ticks afterwards);
  * the tracker's own file is edited by a **separate process** -- the test
    process holds no tracker, no governor and no adapter at that moment, so an
    edit that exists only in an object's memory cannot be what is found;
  * the new governor is constructed after the edit, over the same store and the
    edited file, and its **first** tick withdraws the ask, naming the changed
    acceptance text.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof4_closure_edit.py" -v
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
import test_gov_closing_way as closing  # noqa: E402

TICKET = closing.TICKET
KitBase = closing.KitBase

EDITOR = r'''
import json
import os
import sys

path, key, body = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, encoding="utf-8") as handle:
    world = json.load(handle)
seat = world["tickets"][key]
seat["body"] = body
seat["revision"] = int(seat.get("revision") or 0) + 1
temporal = path + ".edit"
with open(temporal, "w", encoding="utf-8", newline="\n") as handle:
    handle.write(json.dumps(world, indent=1, sort_keys=True))
os.replace(temporal, path)
'''


class EditOnDisk(gov_kit.GovCase):
    """The closing suite's fixture, edited while nothing of it is alive."""

    prepare = closing.ClosingBase.prepare
    governor_for = closing.ClosingBase.governor_for
    project = closing.ClosingBase.project
    merge = closing.ClosingBase.merge
    tracker_state = closing.ClosingBase.tracker_state
    record_verdict = closing.ClosingBase.record_verdict
    session = closing.ClosingBase.session
    start_run = closing.ClosingBase.start_run
    completion = closing.ClosingBase.completion
    answer = closing.ClosingBase.answer
    done_line = closing.ClosingBase.done_line
    tick = closing.ClosingBase.tick
    row = closing.ClosingBase.row
    comments = closing.ClosingBase.comments
    ticket_state = closing.ClosingBase.ticket_state
    tracker_ticket_state = closing.ClosingBase.tracker_ticket_state
    ticket = KitBase.ticket
    flush = KitBase.flush
    rows = KitBase.rows
    items = KitBase.items
    git_commit = KitBase.git_commit

    def setUp(self):
        gov_kit.GovCase.setUp(self)
        import ledger
        self.ledger = ledger.Ledger(conn=self.conn)
        self.bodies = {}
        self.tracker_path = Path(self.roots.tmp) / "tracker.json"
        self.flush()
        self.number = None
        self.one = None

    def edit_in_a_process(self, body):
        """The file's edit, made by a process that holds no object of ours."""
        script = Path(self.roots.tmp) / "edit_tracker.py"
        script.write_text(EDITOR, encoding="utf-8", newline="\n")
        run = subprocess.run(
            [sys.executable, str(script), str(self.tracker_path), TICKET, body],
            capture_output=True, text=True, timeout=120,
            encoding="utf-8", errors="replace")
        self.assertEqual(run.returncode, 0,
                         "the edit's own process failed: %r" % run.stderr[-400:])
        return json.loads(self.tracker_path.read_text(encoding="utf-8"))

    def test_a_file_edit_with_no_tracker_alive_withdraws_on_the_first_tick(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        self.answer(governor, closing.done_ask.done_line(TICKET,
                                                        asked["record"]))
        # the governor stops; this process keeps neither it nor its tracker
        governor.close()
        del governor
        moved = closing.kit.body(closing.kit.PROOF,
                                 [closing.kit.ITEM_ONE + ", now with a second "
                                  "sentence", closing.kit.ITEM_TWO])
        world = self.edit_in_a_process(moved)
        self.assertEqual(world["tickets"][TICKET]["body"], moved,
                         "the file does not carry the edit before the restart")
        # the governor that reads the file next is constructed after the edit
        restarted = self.governor_for(self.one)
        self.assertEqual(str(restarted._raw_tracker.tickets[TICKET].body), moved)
        second = self.tick(restarted)
        row = self.row(second)
        self.assertEqual(row["state"], "withdrawn", second.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        self.assertEqual(self.tracker_ticket_state(restarted), "INTEGRATE")
        self.assertIn("acceptance text changed",
                      " ".join(str(one) for one in row.get("missing") or ()),
                      "the withdrawal names the changed text: %r" % (row,))


if __name__ == "__main__":
    unittest.main()
