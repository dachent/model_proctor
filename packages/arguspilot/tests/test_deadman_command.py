#!/usr/bin/env python3
"""GOV-1: the off-machine dead-man runs as a shipped command, outside the governor.

The plan's dead-man is a rule the tracker (or a scheduler) fires while the
governor may be hung: it reads the newest beat the tracker holds, decides, and
posts the page, keyed so a repeated run does not page twice. `gov/deadman.py
--config … --now …` is that run as a process of its own: no governor lock, no
tick, no restart. The tests drive the shipped command over the fake family and
the file tracker, so the page the tracker holds is the command's own write.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_deadman_command.py" -v
"""
import json
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
_CORE = _REPO / "core"
for _path in (_HERE, _PKG, str(_PKG / "gov"), _CORE, _CORE / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402

COMMAND = _PKG / "gov" / "deadman.py"
HEARTBEAT = "HB-1"
PAGE = "PAGE-1"


class Command(gov_kit.GovCase):
    """One root, one file tracker, and the command as a process."""

    def tracker(self):
        import durable_tracker
        path = self.roots.tmp / "tracker.json"
        tracker = durable_tracker.JsonTracker(path, seed_tickets={
            HEARTBEAT: {"state": "In Progress", "title": "the beat's issue"},
            PAGE: {"state": "In Progress", "title": "the page's issue"}})
        self.tracker_path = path
        return tracker

    def beat(self, epoch):
        import durable_tracker
        tracker = self.tracker()
        tracker.comments.setdefault(HEARTBEAT, []).append(ifc.Comment(
            "beat-1", "acct-governor", "2026-12-26T00:00:00",
            body="bvh:heartbeat:%.3f" % float(epoch)))
        tracker._save()
        return tracker

    def config(self):
        return {"db": str(self.roots.db), "state": str(self.roots.state),
                "heartbeat_ticket": HEARTBEAT, "page_ticket": PAGE,
                "adapters": "fake", "fake_tracker": str(self.tracker_path),
                "targets": [dict(gov_kit.TARGET)]}

    def run_command(self, now):
        path = self.roots.tmp / "governor.json"
        path.write_text(json.dumps(self.config()), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-X", "utf8", str(COMMAND),
             "--config", str(path), "--now", "%.3f" % float(now)],
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            cwd=str(_REPO))
        body = None
        try:
            body = json.loads(done.stdout)
        except ValueError:
            body = None
        return done, body

    def pages(self):
        import durable_tracker
        tracker = durable_tracker.JsonTracker(self.tracker_path)
        return [one for one in tracker.comments.get(PAGE, ())
                if str(getattr(one, "key", "") or "").startswith("bvh:page:")
                or "bvh:page:" in str(getattr(one, "body", "") or "")]

    def test_a_stale_beat_pages_once_and_a_second_run_does_not(self):
        now = time.time()
        self.beat(now - 2000.0)                # older than the 15-minute window
        done, body = self.run_command(now)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertEqual(body.get("state"), "ran", body)
        self.assertEqual((body.get("decision") or {}).get("page"),
                         "governor_stale", body)
        self.assertEqual((body.get("page") or {}).get("state"), "written", body)
        written = self.pages()
        self.assertEqual(len(written), 1, written)
        self.assertIn("bvh:page:", str(written[0].body), written)
        # the rule's own state stops a second page of this episode
        done, body = self.run_command(now)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertTrue((body.get("page") or {}).get("skipped"), body)
        self.assertEqual(len(self.pages()), 1, self.pages())
        # and with the rule's memory lost, the tracker's own key still does
        (Path(self.roots.state) / "deadman.json").unlink()
        done, body = self.run_command(now)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertEqual((body.get("page") or {}).get("skipped"),
                         "the tracker already holds this page's key", body)
        self.assertEqual(len(self.pages()), 1, self.pages())

    def test_a_fresh_beat_pages_nothing(self):
        now = time.time()
        self.beat(now - 10.0)
        done, body = self.run_command(now)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertIsNone((body.get("decision") or {}).get("page"), body)
        self.assertEqual(self.pages(), [])

    def test_no_beat_pages_unknown_and_a_missing_ticket_refuses(self):
        self.tracker()
        now = time.time()
        done, body = self.run_command(now)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertEqual((body.get("decision") or {}).get("page"),
                         "governor_unknown", body)
        self.assertEqual(len(self.pages()), 1, self.pages())
        # a configuration that names no page ticket refuses by name, exit 2
        path = self.roots.tmp / "broken.json"
        body_config = self.config()
        body_config.pop("page_ticket")
        path.write_text(json.dumps(body_config), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-X", "utf8", str(COMMAND), "--config", str(path)],
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            cwd=str(_REPO))
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertEqual(json.loads(done.stdout).get("code"),
                         "argument_missing", done.stdout)


if __name__ == "__main__":
    import unittest
    unittest.main()
