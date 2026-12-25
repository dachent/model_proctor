"""Status, ETA and tracker view: an unreadable source is never empty or fine."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import state_service  # noqa: E402
import views  # noqa: E402


def write_snapshot(root, payload, *, tick=7, at="2026-12-24T12:00:00"):
    state_service.write_snapshot(root, payload, tick, at=at)


class Status(unittest.TestCase):
    def state(self, payload, **kwargs):
        scratch = tempfile.mkdtemp(prefix="views-state-")
        write_snapshot(scratch, payload, **kwargs)
        return scratch

    def row(self, answer, name):
        return next(one for one in answer["rows"] if one["name"] == name)

    def test_an_unreadable_source_is_unreadable_never_empty(self):
        now = "2026-12-24T12:00:30"
        payload = {
            "last_tick": {"at": "2026-12-24T12:00:20", "value": 7},
            "restriction_read": None,
            "tracker_read": {"at": "2026-12-24T25:99", "value": "ok"},
            "backup": {"at": "2026-12-20T00:00:00", "value": "done"},
            "wal_bytes": "large",
            "usage": {"at": "2026-12-24T12:00:20", "value": ["oops"]},
        }
        answer = views.status(self.state(payload), now=now)
        self.assertEqual(self.row(answer, "last_tick")["state"], "OK")
        self.assertEqual(self.row(answer, "restriction_read")["state"],
                         "UNREADABLE")
        self.assertEqual(self.row(answer, "tracker_read")["state"],
                         "UNREADABLE")
        self.assertEqual(self.row(answer, "backup")["state"], "STALE")
        self.assertEqual(self.row(answer, "wal_bytes")["state"], "UNREADABLE")
        self.assertEqual(self.row(answer, "usage")["state"], "UNREADABLE")
        self.assertEqual(self.row(answer, "usage")["why"], "not a reading")
        text = views.render_status(answer)
        self.assertIn("restriction read: UNREADABLE", text)
        self.assertIn("oldest spool request: UNREADABLE", text)
        self.assertNotIn(": 0", text)

    def test_a_future_dated_reading_is_unreadable(self):
        now = "2026-12-24T12:00:00"
        payload = {"last_tick": {"at": "2026-12-25T12:00:00",
                                 "value": 7}}
        answer = views.status(self.state(payload), now=now)
        self.assertEqual(self.row(answer, "last_tick")["state"], "UNREADABLE")
        self.assertIn("future", self.row(answer, "last_tick")["why"])

    def test_a_missing_or_half_written_snapshot_is_stale_not_healthy(self):
        for body in (None, "{not json", ""):
            scratch = tempfile.mkdtemp(prefix="views-state-")
            path = Path(scratch) / "snapshot.json"
            if body is not None:
                path.write_text(body, encoding="utf-8")
            answer = views.status(scratch, now="2026-12-24T12:00:00")
            self.assertTrue(answer["snapshot"]["stale"])
            self.assertTrue(all(one["state"] == "UNREADABLE"
                                for one in answer["rows"]))
            text = views.render_status(answer)
            self.assertTrue(text.startswith("SNAPSHOT: STALE"))
            self.assertNotIn("SNAPSHOT: OK", text)

    def test_an_old_snapshot_is_stale_and_names_its_reason(self):
        scratch = self.state({"last_tick": {"at": "2026-12-23T00:00:00",
                                            "value": 1}},
                             at="2026-12-23T00:00:00")
        answer = views.status(scratch, now="2026-12-24T12:00:00")
        self.assertTrue(answer["snapshot"]["stale"])
        self.assertEqual(answer["snapshot"]["reason"], "snapshot_stale")

    def test_a_wrong_shape_status_answer_is_refused(self):
        with self.assertRaises(views.ViewRefused):
            views.render_status({"rows": "no"})


class Eta(unittest.TestCase):
    def test_eta_without_basis_is_not_shown_and_with_basis_carries_its_error(self):
        empty = views.eta([], 3)
        self.assertFalse(empty["shown"])
        self.assertIn("not shown", views.render_eta(empty))
        answer = views.eta([{"seconds": 100}, {"seconds": 200},
                            {"seconds": 300}], 2,
                           now="2026-12-24T12:00:00")
        self.assertTrue(answer["shown"])
        self.assertEqual(answer["basis"]["n"], 3)
        self.assertEqual(answer["basis"]["median_seconds"], 200)
        self.assertEqual(answer["estimate_seconds"], 400)
        text = views.render_eta(answer, actual_seconds=500)
        self.assertIn("median 200s", text)
        self.assertIn("error", text)
        error = views.eta_error(answer, 500)
        self.assertTrue(error["measured"])
        self.assertEqual(error["error_seconds"], -100)

    def test_one_bad_cycle_row_is_named_and_does_not_stop_the_others(self):
        answer = views.eta([{"seconds": 100}, {"seconds": "fast"},
                            {"seconds": -1}], 1)
        self.assertTrue(answer["shown"])
        self.assertEqual(answer["basis"]["n"], 1)
        self.assertEqual(len(answer["named"]), 2)

    def test_no_actual_finish_means_no_error_and_not_a_zero(self):
        answer = views.eta([{"seconds": 100}], 1)
        error = views.eta_error(answer, None)
        self.assertFalse(error["measured"])
        self.assertIn("not measured", views.render_eta(answer))


class Tracker(unittest.TestCase):
    def test_the_board_shows_the_ledger_state_and_flags_divergence(self):
        ledger = [{"ticket": "TIKE-1", "state": "CODING"},
                  {"ticket": "TIKE-2", "state": "VERIFY"}]
        tracker = [{"ticket": "TIKE-1", "state": "DONE"},
                   {"ticket": "TIKE-2", "state": "VERIFY"}]
        answer = views.tracker_view(ledger, tracker)
        self.assertEqual(answer["divergent"], ["TIKE-1"])
        text = views.render_tracker(answer)
        self.assertIn("TIKE-1: ledger=CODING tracker=DONE DIVERGENT", text)
        self.assertNotIn("TIKE-2: ledger=VERIFY tracker=VERIFY DIVERGENT", text)

    def test_a_missing_or_half_written_tracker_row_is_divergent(self):
        ledger = [{"ticket": "TIKE-1", "state": "CODING"},
                  {"ticket": "TIKE-2", "state": "VERIFY"}]
        tracker = [{"ticket": "TIKE-1", "state": ""}]
        answer = views.tracker_view(ledger, tracker)
        rows = {one["ticket"]: one for one in answer["entries"]}
        self.assertEqual(rows["TIKE-1"]["tracker"], "unreadable")
        self.assertTrue(rows["TIKE-1"]["divergent"])
        self.assertIsNone(rows["TIKE-2"]["tracker"])
        self.assertTrue(rows["TIKE-2"]["divergent"])

    def test_the_same_answer_after_a_restart(self):
        ledger = [{"ticket": "TIKE-1", "state": "CODING"}]
        tracker = [{"ticket": "TIKE-1", "state": "DONE"}]
        first = views.tracker_view(ledger, tracker)
        again = views.tracker_view(ledger, tracker)
        self.assertEqual(first, again)


class Shipped(unittest.TestCase):
    def test_the_cli_renders_status_and_tracker(self):
        with tempfile.TemporaryDirectory(prefix="views-cli-") as scratch:
            write_snapshot(scratch, {"last_tick": {
                "at": "2026-12-24T12:00:00", "value": 3}})
            done = run_module("views.py", "status", "--state", scratch,
                              "--now", "2026-12-24T12:00:30")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("last completed tick", done.stdout)
            ledger = Path(scratch) / "ledger.json"
            tracker = Path(scratch) / "tracker.json"
            ledger.write_text(json.dumps([{"ticket": "TIKE-1",
                                           "state": "CODING"}]),
                              encoding="utf-8")
            tracker.write_text(json.dumps([{"ticket": "TIKE-1",
                                            "state": "DONE"}]),
                               encoding="utf-8")
            done = run_module("views.py", "tracker", "--ledger", str(ledger),
                              "--tracker", str(tracker))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("DIVERGENT", done.stdout)

    def test_a_half_written_cycles_file_is_one_typed_refusal(self):
        with tempfile.TemporaryDirectory(prefix="views-cli-") as scratch:
            path = Path(scratch) / "cycles.json"
            path.write_text("[not json", encoding="utf-8")
            done = run_module("views.py", "eta", "--cycles", str(path),
                              "--remaining", "1")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["code"], "view_unreadable")


if __name__ == "__main__":
    unittest.main()
