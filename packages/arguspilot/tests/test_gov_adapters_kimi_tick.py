#!/usr/bin/env python3
"""WIRE-C: `gov/tick.py` as a process, on the `kimi-code` family, over recordings.

The proof the lane owes: a governor process that starts on the production family,
reads a ticket through the real `JiraTrackerAdapter`, starts a lane through the
real `SessionHost` on the host's own loopback server (`tests/smoke/host_server.py`
as a process of its own), writes one page through the outbound gate and the
remote-write intents, and — when the governor is killed inside that write — the
next process settles it by the real lookup and writes nothing twice.

The tracker and the code host stand behind **recordings** the config names
(`module:attr` factories), so nothing reaches a network; the credential is an
invented reader. Every answer is invented text.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_adapters_kimi_tick.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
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
import jira_adapter  # noqa: E402
import selftest_gate  # noqa: E402
import state_schema  # noqa: E402
import kimi_fixtures as fx  # noqa: E402

LANE = "s7a/lane-a"
TICKET = "PROJ-9"


class Smoke(unittest.TestCase):
    """One governor root, one host process, and the config the family reads."""

    def setUp(self):
        self.saved = {name: os.environ.get(name) for name in
                      ("ARGUS_SELFTEST", "KIMI_FIXTURES_SCENE",
                       "PYTHONPYCACHEPREFIX")}
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.roots = gov_kit.Roots()
        self.conn = self.roots.migrated_store()
        self.tmp = self.roots.tmp
        self.project = fx.project_file(self.tmp)
        self.scene_path = self.tmp / "scene.json"
        self.host_folder = self.tmp / "instances"
        self.host = None
        self.bitbucket = False
        self.guest = []
        self.addCleanup(self._tidy)

    def _tidy(self):
        for process in reversed(self.guest):
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)
        try:
            if self.host is not None:
                self.host.stdin.write(json.dumps({"call": "stop"}) + "\n")
                self.host.stdin.flush()
                self.host.wait(timeout=30)
        except Exception:                      # noqa: BLE001 - it went
            if self.host is not None and self.host.poll() is None:
                self.host.kill()
                self.host.wait(timeout=30)
        try:
            self.conn.close()
        except Exception:                      # noqa: BLE001 - closed
            pass
        self.roots.close()
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        sys.pycache_prefix = self.saved_prefix

    # -- the world ---------------------------------------------------------
    def start_host(self):
        self.host = subprocess.Popen(
            [sys.executable, "-X", "utf8",
             str(_HERE / "smoke" / "host_server.py"),
             "--instances", str(self.host_folder)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(_REPO), env=self.child_env())
        self.guest.append(self.host)
        line = self.host.stdout.readline()
        ready = json.loads(line)
        self.assertTrue(ready.get("ready"), line)
        return ready

    def host_call(self, body):
        self.host.stdin.write(json.dumps(body) + "\n")
        self.host.stdin.flush()
        return json.loads(self.host.stdout.readline())

    def child_env(self):
        env = dict(os.environ)
        env.pop("PYTHONPYCACHEPREFIX", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env[selftest_gate.ENV] = jira_adapter.selftest_token()
        env["KIMI_FIXTURES_SCENE"] = str(self.scene_path)
        return env

    def use_bitbucket(self):
        """The target repos' host: it can state the push restriction GitHub cannot."""
        body = json.loads(Path(self.project).read_text(encoding="utf-8"))
        body["code"]["host"] = "bitbucket"
        Path(self.project).write_text(json.dumps(body), encoding="utf-8")
        self.bitbucket = True
        return self.project

    def write_scene(self, **over):
        body = fx.scene(key=TICKET, state="To Do",
                        ticket={"summary": "an invented ticket"})
        for other in ("PROJ-1", "PROJ-7"):
            body["tickets"][other] = dict(body["tickets"][TICKET], key=other)
        body.update(over)
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        return body

    def config(self, page=True, **over):
        block = {"family": "kimi-code", "project": str(self.project),
                 "tracker_transport": "kimi_fixtures:tracker_transport",
                 "code_transport": "kimi_fixtures:code_transport",
                 "code_credential": "kimi_fixtures:code_credential",
                 "session_root": str(self.host_folder),
                 "session_token": str(self.host_folder / "server.token")}
        block.update(over.pop("block", {}))
        target = {"key": "t-1", "lane": LANE, "repo": "example/assignment",
                  "tracker_ticket": TICKET, "base_ref": "integration/s1",
                  "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                                  "publish": {"surfaces": ["comment"]}},
                  "selection": {"keys": [TICKET]}}
        import hashlib
        body = self.roots.config(adapters=block, page_ticket=TICKET,
                                 project=str(self.project),
                                 project_sha256=hashlib.sha256(
                                     Path(self.project).read_bytes()).hexdigest(),
                                 targets=[target], roster=["fake/one"],
                                 **over)
        if page:
            # the release no longer matches its manifest: the tick's one page,
            # and the same condition on every tick after it
            extra = Path(self.roots.release) / "an-extra-file.txt"
            extra.write_text("not in the manifest\n", encoding="utf-8")
            body["installed"] = True
        return body

    def tick(self, page=True, **over):
        """One tick as a process of its own; the report it prints, and the code."""
        config = self.config(page=page, **over)
        path = self.tmp / ("governor-%d.json" % len(self.guest))
        path.write_text(json.dumps(config), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-X", "utf8",
             str(_HERE / "kimi_fixtures.py"), "--config", str(path), "--once"],
            capture_output=True, text=True, encoding="utf-8", timeout=240,
            cwd=str(_REPO), env=self.child_env())
        try:
            report = json.loads(done.stdout)
        except ValueError:
            self.fail("the tick printed no JSON report: %r" % (done.stderr[-800:],))
        return done, report

    def comments(self):
        body = json.loads(self.scene_path.read_text(encoding="utf-8"))
        return [row for ticket in body["tickets"].values()
                for row in ticket.get("comments") or ()]

    # -- the proofs ---------------------------------------------------------
    def test_a_tick_runs_the_family_and_starts_a_lane(self):
        """The shipped start-up path, on the production family, over the recordings.

        In this process the kit's own seat stand-in and room are the test's (a
        governor of its own cannot be given them); everything else — the family's
        build, the gate, the dispatch, the session host — is the shipped one.
        """
        self.write_scene()
        self.use_bitbucket()
        self.start_host()
        import gov
        import tick
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {"ok": True, "model": (models or ["fake/one"])[0],
                                     "state": "passed", "reason": "the test's seat",
                                     "lock": "checked", "observed": bool(observed)})
        config = self.config(page=False)
        config["adapters"] = self.block_for_process()
        governor = tick.Governor(config)
        try:
            report = governor.run_tick()
        finally:
            governor.close()
        self.assertEqual(report.adapters["family"], "kimi-code")
        self.assertEqual(report.adapters["tracker"], "JiraTrackerAdapter")
        self.assertEqual(report.adapters["session_host"], "SessionHost")
        # The board is read over the project's own selection, through the family's
        # tracker (TRK-1's reader, wired by WIRE-A's package 1).
        self.assertEqual(report.dispatch["readiness"]["status"], "READY",
                         report.dispatch["readiness"])
        # The CFG-2 preflight reads the mandatory settings from the host. On the
        # target repos' host the push restriction is stated (it is a rule kind
        # there); `owner_only_merge` is not stated by either shipped host, so
        # dispatch is refused with that setting named -- a hosts gap (WIRE-D) and
        # the reason the lane-start row is BLOCKED, never PASS.
        refused_dispatch = [row for row in report.dispatch["refused"]
                            if row.get("target") == "t-1"]
        self.assertTrue(refused_dispatch, report.dispatch)
        self.assertEqual(refused_dispatch[0]["code"], "policy_refused")
        self.assertEqual(refused_dispatch[0]["settings"]["setting"],
                         "owner_only_merge")
        sessions = self.host_call({"call": "state"})["sessions"]
        self.assertEqual(sessions, {}, "nothing was started: the preflight refused")
        self.assertEqual(self.comments(), [], "a clean tick writes none")

    def test_a_status_in_no_list_holds_the_ticket_and_is_named_once(self):
        """The board, read in the tick: a word in no list is blocked, one page."""
        self.write_scene()
        body = json.loads(self.scene_path.read_text(encoding="utf-8"))
        # the project's own selection carries the word in no list
        body["tickets"]["PROJ-7"]["state"] = "In Review Somewhere"
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        self.start_host()
        import gov
        import tick
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {"ok": True, "model": "fake/one",
                                     "state": "passed", "reason": "the test's",
                                     "lock": "checked", "observed": True})
        config = self.config(page=False)
        config["adapters"] = self.block_for_process()
        governor = tick.Governor(config)
        try:
            first = governor.run_tick()
            second = governor.run_tick()
        finally:
            governor.close()
        board = first.dispatch["readiness"]
        # one ticket in the selection carries no word the project lists: it is
        # held, named with its cause, and the board's own status still answers for
        # the rest (readiness judges each ticket; the adapter judges none)
        held = [row for row in board.get("blocked") or ()
                if row.get("key") == "PROJ-7"]
        self.assertTrue(held, board)
        self.assertEqual(held[0]["reason"], "state_not_workable")
        self.assertEqual(held[0]["cause"], "state_unknown",
                         "a word in no list is unknown, not held and not done")
        self.assertEqual(board["status"], "READY", board)
        # and the same board is one verdict, not a new one every tick
        self.assertEqual(second.dispatch["readiness"]["recorded"],
                         board["recorded"])
        self.assertEqual(second.dispatch["readiness"]["digest"],
                         board["digest"])
        self.assertEqual(first.dispatch["started"], [], first.dispatch)

    def block_for_process(self):
        """The family's block with the objects themselves (a config JSON cannot)."""
        import hashlib
        return {"family": "kimi-code", "project": str(self.project),
                "project_sha256": hashlib.sha256(
                    Path(self.project).read_bytes()).hexdigest(),
                "tracker_transport": fx.FileScene(self.scene_path),
                "code_transport": fx.Recording(
                    fx.bitbucket_table() if self.bitbucket
                    else fx.github_table()),
                "code_credential": fx.credential(),
                "session_root": str(self.host_folder),
                "session_token": str(self.host_folder / "server.token")}

    def test_one_condition_is_one_page_over_two_ticks(self):
        self.write_scene()
        self.start_host()
        _first, one = self.tick()
        _second, two = self.tick()
        paged = [row for row in self.comments() if "bvh:page:" in row["body"]]
        self.assertEqual(len(paged), 1,
                         "one condition, one object: %s" % paged)
        for report in (one, two):
            named = [row for row in report["pages"]
                     if row.get("code") == "release_changed"]
            self.assertEqual(len(named), 1, report["pages"])

    def test_a_kill_during_the_page_write_is_settled_by_the_real_lookup(self):
        """The write stands, the reply never comes back, and the next tick looks."""
        self.write_scene(stall="comment")
        self.start_host()
        config = self.config()
        path = self.tmp / "killed.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, "-X", "utf8",
             str(_HERE / "kimi_fixtures.py"), "--config", str(path), "--once"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", cwd=str(_REPO), env=self.child_env())
        self.guest.append(process)
        marker = self.scene_path.with_suffix(".stalling")
        deadline = time.monotonic() + 120
        while not marker.exists() and process.poll() is None                 and time.monotonic() < deadline:
            time.sleep(0.05)
        stood = self.comments()
        self.assertTrue(marker.exists(), "the write was never entered")
        self.assertEqual(len(stood), 1, "the write stood before the kill")
        process.kill()
        process.wait(timeout=30)
        # the stall is gone; the next process runs the same tick and looks
        body = json.loads(self.scene_path.read_text(encoding="utf-8"))
        body["stall"] = None
        self.scene_path.write_text(json.dumps(body), encoding="utf-8")
        self.scene_path.with_suffix(".release").write_text("go\n",
                                                          encoding="utf-8")
        done, report = self.tick()
        self.assertEqual(done.returncode, 0, done.stderr[-1200:])
        self.assertEqual(len([row for row in self.comments()
                              if "bvh:page:" in row["body"]]), 1,
                         "one object for one condition, after the kill too")
        key = [row for row in report["pages"] if row.get("key")][0]["key"]
        found = self.build_tracker().lookup_by_key(key)
        self.assertEqual(found.kind, "comment", found)
        self.assertTrue(found.remote_id, "the object the key names has an id")
        check = state_schema.open_control(self.roots.db, create=False)
        try:
            self.assertEqual(
                check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            rows = check.execute(
                "SELECT COUNT(*) FROM remote_write_results").fetchone()
        finally:
            check.close()
        self.assertGreater(rows[0], 0, "the intent was recorded before the write")

    def build_tracker(self):
        """The same family's tracker, in this process, over the same recording."""
        import adapters
        import hashlib
        return adapters.build({
            "family": "kimi-code", "project": self.project,
            "project_sha256": hashlib.sha256(
                Path(self.project).read_bytes()).hexdigest(),
            "tracker_transport": fx.FileScene(self.scene_path),
            "code_transport": fx.Recording(fx.github_table()),
            "code_credential": fx.credential(),
            "session_root": str(self.host_folder),
            "session_token": str(self.host_folder / "server.token")}).tracker


if __name__ == "__main__":
    unittest.main()
