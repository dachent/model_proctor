#!/usr/bin/env python3
"""LED-4 at the tick process: killed after a page landed, before the reply (hole 7).

The governor's own remote write is a page (`gov/pages.py`, kind `page`); it
opens no pull request (the lane does) and its bar check is the bar's own write.
Here the shipped governor runs as **its own process** (`gov/tick.py --config
--once`), the page's comment lands in the durable tracker, the tracker's reply is
held open by its delay file, and the process is killed inside that window. After
the restart the intent is settled by one look-up: one comment for the key, one
completed result row, no second write — read from the tracker file and the
store, never from the runner's own word.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_tick_kill.py" -v
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_REPO / "core", _REPO / "core" / "tests", _PKG, _PKG / "gov",
              _HERE, _HERE / "smoke"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import durable_tracker  # noqa: E402
import gov_kit  # noqa: E402
import preflight  # noqa: E402

TICK = _PKG / "gov" / "tick.py"
HOST_SERVER = _HERE / "smoke" / "host_server.py"
LATE_CLOCK = _HERE / "smoke" / "late_clock"
TICKET = adapter_doubles.TICKET


def child_env(tmp, offset=None):
    """The kit's one child environment: the room, and the clock step if asked."""
    extra = (LATE_CLOCK,) if offset else ()
    overrides = ({"BVH_SMOKE_CLOCK_OFFSET_S": "%g" % float(offset)}
                 if offset else {})
    return gov_kit.child_env(temp=tmp, extra=extra, **overrides)


def last_json(text):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            body = json.loads(line)
        except ValueError:
            continue
        if isinstance(body, dict):
            return body
    return None


class World:
    """One temporary governor root, the durable tracker and a host process."""

    def __init__(self):
        self.roots = gov_kit.Roots()
        self.tmp = Path(self.roots.tmp)
        self.db = Path(self.roots.db)
        self.tracker_path = self.tmp / "tracker.json"
        self.host_dir = self.tmp / "host"
        self.host_dir.mkdir(parents=True, exist_ok=True)
        self.host = None
        self.lock = self.tmp / "versions.lock.json"
        self.config_path = Path(self.roots.gov) / "config.json"
        self.tracker = durable_tracker.JsonTracker(self.tracker_path)
        self.roots.migrated_store().close()
        self._write_lock()
        self.config()

    def _write_lock(self):
        observed = preflight.observe_all()
        licences = {"kimi_code": "proprietary", "superpowers": "MIT",
                    "gitleaks": "MIT", "python": "PSF-2.0"}
        components = {}
        for name in preflight.REQUIRED:
            seen = observed.get(name) or {}
            components[name] = {"version": str(seen.get("version") or "0"),
                                "licence": licences.get(name, "unknown"),
                                "sha256": None}
        self.lock.write_text(json.dumps(
            {"schema": "bvh.versions/v1", "components": components},
            indent=1, sort_keys=True), encoding="utf-8")

    def config(self, delay=0.0):
        body = self.roots.config(
            targets=[dict(gov_kit.TARGET)], roster=["fake/one"],
            lock=str(self.lock), fake_host=str(self.host_dir),
            fake_tracker=str(self.tracker_path))
        body["page_ticket"] = TICKET
        delay_file = durable_tracker.delay_path(self.tracker_path)
        if delay:
            delay_file.write_text(json.dumps({"seconds": float(delay)}),
                                  encoding="utf-8")
        elif delay_file.exists():
            delay_file.unlink()
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        return body

    def start_host(self):
        self.host = subprocess.Popen(
            [sys.executable, "-B", str(HOST_SERVER), "--instances",
             str(self.host_dir), "--server-id", "srv-tick-kill"],
            env=child_env(self.tmp), cwd=str(self.tmp), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ready = json.loads(self.host.stdout.readline())
        if not ready.get("ready"):
            raise RuntimeError("the host did not start: %r" % (ready,))

    def tick(self, timeout=180, offset=None):
        """One tick as its own process; `offset` steps only this process's clock."""
        env = child_env(self.tmp, offset)
        proc = subprocess.run(
            gov_kit.governor_start(TICK, ["--config",
                                          self.config_path, "--once"]),
            env=env, cwd=str(self.tmp),
            capture_output=True, text=True, timeout=timeout)
        return {"rc": proc.returncode, "report": last_json(proc.stdout),
                "err": proc.stderr[-2000:]}

    def spawn(self):
        return subprocess.Popen(
            gov_kit.governor_start(TICK, ["--config",
                                          self.config_path, "--once"]),
            env=child_env(self.tmp), cwd=str(self.tmp),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def rows(self, sql, args=()):
        import sqlite3
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def pages(self):
        return self.tracker.page_comments(TICKET, "bvh:page:")

    def close(self):
        if self.host is not None:
            try:
                self.host.stdin.write(json.dumps({"call": "stop"}) + "\n")
                self.host.stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                self.host.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.host.kill()
                self.host.wait(timeout=10)
            for handle in (self.host.stdin, self.host.stdout, self.host.stderr):
                try:
                    handle.close()
                except (OSError, ValueError, AttributeError):
                    pass
        self.roots.close()


class KillAfterTheWrite(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.close)

    def test_a_kill_inside_the_page_write_leaves_one_comment_one_row(self):
        world = self.world
        world.start_host()
        world.tracker.finish(TICKET, "DONE")
        self.assertEqual(world.tick()["rc"], 0, "the warm tick refused")
        # the condition: the installed release file changes, so the next tick
        # opens `release_changed` and pages it
        changed = Path(world.roots.release) / "gov" / "tick.py"
        installed = changed.read_text(encoding="utf-8")
        changed.write_text(installed + "# changed by the kill test\n",
                           encoding="utf-8")
        world.config(delay=6.0)
        before = len(world.pages())
        proc = world.spawn()
        landed = False
        deadline = time.time() + 60
        while time.time() < deadline:
            if len(world.pages()) > before:
                landed = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        self.assertTrue(landed, "the page's comment never landed")
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)
        for handle in (proc.stdin, proc.stdout, proc.stderr):
            try:
                handle.close()
            except (OSError, ValueError, AttributeError):
                pass
        self.assertNotEqual(proc.returncode, 0,
                            "the process finished before the kill")
        # the condition is gone when the governor comes back: the release file
        # is the installed one again, so nothing asks for that key a second time
        changed.write_text(installed, encoding="utf-8")
        world.config(delay=0.0)
        # the killed process's remote-write lease outlives it: the restart runs
        # on a clock moved past that lease, the way the tick would run at that
        # time — the rule (one write per intent) is not shortened for the test
        first = world.tick()
        held = world.rows("SELECT ends_at FROM leases WHERE kind='remote_write' "
                          "AND state='held'")
        offset = 0.0
        if held:
            import datetime
            ends = max(str(one["ends_at"]) for one in held)
            end = datetime.datetime.strptime(ends, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)
            now = datetime.datetime.now(datetime.timezone.utc)
            offset = max(0.0, (end - now).total_seconds()) + 2.0
        second = world.tick(offset=offset)
        self.assertEqual(first["rc"], 0, first)
        self.assertEqual(second["rc"], 0, second)
        rows = world.pages()
        keys = [one.get("key") for one in rows]
        self.assertEqual(len(rows), before + 1, rows)
        self.assertEqual(len(keys), len(set(keys)), "one condition, one key")
        # the second page was really tried while the key was still there: the
        # restart's own report names the key as settled, and the platform still
        # holds exactly one object under it, so the look-up found what it wrote
        key = rows[-1]["key"]              # the page the kill landed in
        self.assertTrue(str(key).startswith("bvh:page:release_changed:"), key)
        tried = []
        for one in (first, second):
            settled = ((one.get("report") or {}).get("dispatch") or {}).get(
                "settled_writes") or {}
            tried.extend(entry.get("key") for entry in settled.get("settled") or ())
        self.assertIn(key, tried,
                      "the restart did not try the key: %s" % (tried,))
        self.assertEqual(len([one for one in world.tracker.all_rows()
                              if one.get("key") == key]), 1,
                         "the key was not on the platform, or was written again")
        intents = world.rows("SELECT state, COUNT(*) AS n FROM "
                             "remote_write_intents WHERE kind='page' "
                             "GROUP BY state")
        results = world.rows("SELECT outcome, COUNT(*) AS n FROM "
                             "remote_write_results GROUP BY outcome")
        self.assertEqual({one["state"] for one in intents}, {"CONFIRMED"},
                         intents)
        # the writer's terminal outcomes: LANDED when the look-up finds the
        # object (an attempt was marked), CONFIRMED when the read-back did; an
        # OUTCOME_UNKNOWN left behind is the open row this test rules out
        outcomes = [one["outcome"] for one in results]
        self.assertTrue(outcomes, results)
        self.assertTrue(set(outcomes) <= {"LANDED", "CONFIRMED"}, outcomes)
        self.assertEqual(len(results), len(intents),
                         "one result row per intent")
        # one of them is the page for the double's red main (GOV-7)
        self.assertEqual(sum(int(one["n"]) for one in results), 5, results)
        integrity = world.rows("PRAGMA integrity_check")
        self.assertEqual(integrity[0]["integrity_check"], "ok")
        ticks = world.rows("SELECT COUNT(*) AS n FROM events WHERE "
                           "entity_type='tick'")
        self.assertGreaterEqual(ticks[0]["n"], 3, ticks)


if __name__ == "__main__":
    unittest.main()
