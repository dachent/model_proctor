#!/usr/bin/env python3
"""The wiring tests: B9, B11, B12 and B14, through the shipped path.

B9 — every start-up and tick fault is typed, one bad marker or spilled line is
moved aside and the next tick goes on, and the session end is one named failure
when its trace store is missing. B11 — red main from the required checks' newest
finished runs, with pending and missing named, per repository. B12 — the landed
sha withdraws an ask when the branch moves. B14 — every row the review called
unreached has its production caller in the tick: release_idle, record_preflight,
ask_after_close (which holds the repo's one remote-write lease) and the row.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_wiring.py" -v
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase, reading  # noqa: E402

import adapter_doubles  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = adapter_doubles.TICKET


def a_run(run_id, sha, status, jobs=("suites",)):
    return ifc.RunView(run_id, sha, status, jobs=jobs)


class Faults(GovCase):
    """B9: typed, moved aside, and the next tick goes on."""

    def test_an_unusable_marker_is_moved_aside_and_the_tick_goes_on(self):
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "bad.json").write_text("[]", encoding="utf-8")
        report = self.tick(self.governor())
        self.assertEqual(len(report.moved_aside), 1, report.moved_aside)
        self.assertTrue(Path(report.moved_aside[0]["path"]).is_file())
        self.assertFalse((folder / "bad.json").exists())
        self.assertTrue(gov_kit.events(self.conn, "tick"))

    def test_a_missing_trace_store_is_one_named_failure(self):
        sid = "sess-9"
        log = self.roots.tmp / "session-9" / "wire.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text('{"type": "context.append_message", "message": '
                       '{"role": "user", "id": "m-1", "content": "x"}}\n',
                       encoding="utf-8")
        self.conn.execute("INSERT INTO sessions(sid, name, state) VALUES(?, ?, "
                          "'active')", (sid, ">> s7a/lane-a"))
        self.conn.commit()
        folder = Path(self.roots.state) / "ended"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log),
             "trace": str(log.parent / "missing-trace.db")}), encoding="utf-8")
        report = self.tick(self.governor())
        self.assertEqual(report.sessions[0]["state"], "failed")
        self.assertIsNotNone(report.sessions[0]["code"])
        self.assertTrue(gov_kit.events(self.conn, "tick"),
                        "the tick record is written")

    def test_the_cli_refuses_an_unknown_key_with_json(self):
        import subprocess
        config = self.roots.config(unknown_key=1)
        path = self.roots.tmp / "governor.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        env = dict(os.environ)
        env.pop("PYTHONPYCACHEPREFIX", None)
        done = subprocess.run(
            [sys.executable, "-X", "utf8", str(gov_kit.GOV / "tick.py"),
             "--config", str(path), "--once"], capture_output=True, text=True,
            timeout=180, env=env, cwd=str(gov_kit.REPO))
        self.assertEqual(done.returncode, 2, done.stderr[-400:])
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], ifc.REQUEST_INVALID)


class RedMain(GovCase):
    """B11: the required checks' newest finished runs, pending and missing named."""

    def _tick(self, runs, required=None):
        """One tick with the code host's runs set first; the governor is closed."""
        import tick
        body = self.roots.config()
        import gov
        gov.register("seats", lambda target, models=None: {
            "ok": True, "model": (models or ["fake/one"])[0]})
        governor = tick.Governor(body)
        try:
            host = governor._raw_code_host
            host.runs = {one.run_id: one for one in runs}
            if required is not None:
                host.required_checks = lambda ref: list(required)
            return governor.run_tick()
        finally:
            governor.close()

    def test_pending_is_pending_and_missing_is_unknown_and_named(self):
        report = self._tick([a_run("r1", adapter_doubles.BASE_SHA, "in_progress",
                                  ("suites",))],
                            required=["suites", "pinned-check"])
        self.assertEqual(report.dispatch["red_main"][0]["state"], "pending")
        report = self._tick([a_run("r2", adapter_doubles.BASE_SHA, "success",
                                  ("suites",))],
                            required=["suites", "pinned-check"])
        self.assertEqual(report.dispatch["red_main"][0]["state"], "unknown")
        self.assertEqual(report.dispatch["red_main"][0]["missing"],
                         ["pinned-check"])

    def test_a_failed_required_run_is_red_even_if_another_passed(self):
        report = self._tick([a_run("r1", adapter_doubles.BASE_SHA, "failure",
                                  ("suites",)),
                            a_run("r2", adapter_doubles.BASE_SHA, "success",
                                  ("lint",))],
                            required=["suites", "lint"])
        red = report.dispatch["red_main"][0]
        self.assertEqual(red["state"], "red", red)
        self.assertEqual(red["failed"], ["suites"])
        self.assertEqual(red["opened"], True)
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM tickets WHERE key=?", (red["ticket"],)).fetchone())

    def test_an_unfinished_run_beside_a_finished_failure_leaves_it_red(self):
        """W13, N12: `mine[-1]` made a pending run hide a finished failure."""
        report = self._tick([a_run("r-old", adapter_doubles.BASE_SHA, "failure",
                                  ("suites",)),
                            a_run("r-new", adapter_doubles.BASE_SHA,
                                  "in_progress", ("suites",))],
                            required=["suites"])
        self.assertEqual(report.dispatch["red_main"][0]["state"], "red",
                         report.dispatch["red_main"][0])
        self.assertEqual(report.dispatch["red_main"][0]["pending"], [])

    def test_the_verdict_does_not_depend_on_the_order_of_the_runs(self):
        """W13: the interface states no order, so the answer cannot use one.

        The frozen `RunView` carries no finish time (R-S2-1 keeps the interface
        frozen), so the one fact the code may order by is the run's own id — and
        the same two runs in either order must answer the same.
        """
        first = self._tick([a_run("r-a", adapter_doubles.BASE_SHA, "failure",
                                  ("suites",)),
                            a_run("r-b", adapter_doubles.BASE_SHA, "success",
                                  ("suites",))],
                           required=["suites"]).dispatch["red_main"][0]
        second = self._tick([a_run("r-b", adapter_doubles.BASE_SHA, "success",
                                   ("suites",)),
                             a_run("r-a", adapter_doubles.BASE_SHA, "failure",
                                   ("suites",))],
                            required=["suites"]).dispatch["red_main"][0]
        self.assertEqual(first["state"], second["state"])
        self.assertEqual(first.get("failed", []), second.get("failed", []))


class Landed(GovCase):
    """B12: a moved landed commit withdraws the ask in the next tick."""

    def test_a_moved_branch_withdraws_the_ask(self):
        governor = self.governor()
        host = governor._raw_code_host
        host.create_branch("step/s7a/lane-a", adapter_doubles.HEAD_SHA, "bvh:1")
        host.open_pr("step/s7a/lane-a", adapter_doubles.BASE_REF, "the lane", "b",
                     "bvh:2")
        dispatch.ask_done(governor.store(), self.conn, TICKET,
                          code_host=host, leases=governor.leases(),
                          repo="example/assignment",
                          base_ref=adapter_doubles.BASE_REF, lane="s7a/lane-a",
                          branch="step/s7a/lane-a",
                          verified_sha=adapter_doubles.HEAD_SHA,
                          acceptance="the acceptance", at=governor.now())
        self.assertEqual(dispatch.asks(self.conn)[TICKET]["state"], "open")
        host.refs["step/s7a/lane-a"] = adapter_doubles.BASE_SHA   # the branch moved
        report = self.tick(governor)
        withdrawn = [one for one in report.dispatch["asks_withdrawn"]
                     if one.get("state") == "withdrawn"]
        self.assertEqual(len(withdrawn), 1, report.dispatch["asks_withdrawn"])
        self.assertIn("landed_sha", withdrawn[0]["changed"])


class Callers(GovCase):
    """B14: each row with no caller now has one in the tick."""

    def test_release_idle_record_preflight_and_the_ask_are_reached(self):
        governor = self.governor()
        host = governor._raw_code_host
        host.create_branch("step/s7a/lane-a", adapter_doubles.HEAD_SHA, "bvh:1")
        host.open_pr("step/s7a/lane-a", adapter_doubles.BASE_REF, "the lane", "b",
                     "bvh:2")
        first = self.tick(governor)
        self.assertIn("idle", first.dispatch, "release_idle runs in the tick")
        started = first.dispatch["started"][0]
        # the run binding writes the branch; the ask reads it there (W10)
        self.assertTrue(started["run"]["bound"], started["run"])
        self.assertEqual(started["run"]["branch"], "step/s7a/lane-a")
        self.assertEqual(self.conn.execute(
            "SELECT branch FROM tickets WHERE key=?", (TICKET,)).fetchone()
            ["branch"], "step/s7a/lane-a")
        dispatch.record_preflight(governor.store(), self.conn, "t-1", "refused",
                                  at=governor.now())
        second = self.tick(governor)
        self.assertEqual([row["target"] for row in second.dispatch["refused"]],
                         ["t-1"], "a recorded preflight refusal is obeyed")
        asked = dispatch.ask_after_close(governor, started["session_id"],
                                         at=governor.now())
        self.assertEqual(asked["state"], "asked", asked)
        self.assertEqual(dispatch.asks(self.conn)[TICKET]["state"], "open")
        self.assertEqual([one for one in governor.leases().held()
                          if one.kind == "remote_write"], [],
                         "the remote-write lease is released after the ask")


if __name__ == "__main__":
    unittest.main()
