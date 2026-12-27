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
from bar import hosts  # noqa: E402

LANE = "s7a/lane-a"
TICKET = "PROJ-9"


class Smoke(unittest.TestCase):
    """One governor root, one host process, and the config the family reads."""

    def setUp(self):
        self.saved = {name: os.environ.get(name) for name in
                      ("ARGUS_SELFTEST", "KIMI_FIXTURES_SCENE",
                       "PYTHONPYCACHEPREFIX", "BVH_PATH_WT")}
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.roots = gov_kit.Roots()
        # a start makes a real worktree under `paths.get("wt")`: this test keeps
        # that under its own root, where no earlier run's folder can stand
        self.wt = self.roots.tmp / "wt"
        self.wt.mkdir(parents=True, exist_ok=True)
        os.environ["BVH_PATH_WT"] = str(self.wt)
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
        """The kit's one child environment, plus this fixture's own three names."""
        return gov_kit.child_env(
            **{selftest_gate.ENV: jira_adapter.selftest_token(),
               "KIMI_FIXTURES_SCENE": str(self.scene_path),
               # the recorded host answers the commit the fixture's real
               # checkout holds
               "KIMI_FIXTURES_MAIN": self.roots.checkout()[1]})

    def use_bitbucket(self):
        """The target repos' host: it can state the push restriction GitHub cannot."""
        body = json.loads(Path(self.project).read_text(encoding="utf-8"))
        body["code"]["host"] = "bitbucket"
        Path(self.project).write_text(json.dumps(body), encoding="utf-8")
        self.bitbucket = True
        return self.project

    PLAN_TEXT = ("## Implementation Plan\n\nthe invented plan for this ticket\n\n"
                 "Status: approved")

    def seed_plan(self, governor):
        """An owner plan on the ticket and in the ledger (PLN-3's gate)."""
        import ledger as ledger_module
        import plan_home
        store = governor.store()
        conn = store.connection()
        plan = governor._raw_tracker.read_plan(TICKET)
        if not plan.digest:
            raise AssertionError("the scene carries no plan to seed")
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (TICKET,)).fetchone() is None:
            store.create_ticket(conn, TICKET, "an invented ticket", at="")
        # the governor's own plan gate may already have recorded it at start
        standing = conn.execute("SELECT 1 FROM plans WHERE ticket_key=? AND "
                                "digest=?", (TICKET, plan.digest)).fetchone()
        if standing is None:
            store.record_plan(conn, "seed-" + TICKET, TICKET, plan.locator,
                              plan.digest, state="VERIFIED",
                              digest_source="owner_plan",
                              owner_source_id="owner",
                              at="2026-12-25T00:00:00")
            plan_home.record_current(
                store, conn, TICKET, digest=plan.digest, locator=plan.locator,
                version=plan.version, author_source="owner",
                cause="owner_plan_consumed", at="2026-12-25T00:00:00")
        return plan

    def write_scene(self, **over):
        body = fx.scene(key=TICKET, state="To Do",
                        ticket={"summary": "an invented ticket"})
        for other in ("PROJ-1", "PROJ-7"):
            body["tickets"][other] = dict(body["tickets"][TICKET], key=other)
        for ticket in body["tickets"].values():
            ticket["comments"] = [
                {"id": "2000", "author": {"accountId": "owner"},
                 "created": "2026-12-24T00:00:00", "body": self.PLAN_TEXT}]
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
                                 repo_checkout=self.roots.checkout()[0],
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
            gov_kit.governor_start(_HERE / "kimi_fixtures.py",
                                   ["--config", path, "--once"]),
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
    def _start(self, host):
        """One tick of the shipped start-up path on `host`; its report."""
        self.write_scene()
        if host == "bitbucket":
            self.use_bitbucket()
        self.start_host()
        import gov
        import tick
        gov.register("seats", lambda target, *, models=None, lock=None,
                     observed=None: {"ok": True,
                                     "model": (models or ["fake/one"])[0],
                                     "state": "passed", "reason": "the test's",
                                     "lock": "checked", "observed": True})
        config = self.config(page=False)
        config["adapters"] = self.block_for_process()
        governor = tick.Governor(config)
        try:
            self.seed_plan(governor)
            report = governor.run_tick()
        finally:
            governor.close()
        return report

    def test_a_lane_starts_on_both_real_hosts(self):
        """The CFG-2 settings read present, the plan gate is fed, a lane runs."""
        for host in ("github", "bitbucket"):
            with self.subTest(host=host):
                self._tidy()
                self.setUp()                  # a fresh world per host
                report = self._start(host)
                self.assertEqual(report.adapters["family"], "kimi-code")
                self.assertEqual(report.adapters["tracker"],
                                 "JiraTrackerAdapter")
                self.assertEqual(report.adapters["session_host"], "SessionHost")
                self.assertEqual(report.dispatch["settings"]["state"], "ok",
                                 report.dispatch["settings"])
                self.assertEqual(report.dispatch["readiness"]["status"],
                                 "READY", report.dispatch["readiness"])
                self.assertEqual(report.dispatch["refused"], [])
                self.assertEqual(len(report.dispatch["started"]), 1,
                                 report.dispatch)
                one = report.dispatch["started"][0]
                self.assertEqual(one["name"], ">> " + LANE)
                self.assertEqual(one["prompt"]["state"], "done", one["prompt"])
                sessions = self.host_call({"call": "state"})["sessions"]
                self.assertEqual([row["title"] for row in sessions.values()],
                                 [">> " + LANE])

    def test_each_of_the_seven_names_missing_refuses(self):
        """One recording per name: the setting reads absent and refuses by name."""
        import settings_preflight as settings
        others = {"bypass_actors": [{"actor_type": "User",
                                     "login": "someone-else"}]}
        cases = {
            "github": {
                "no_direct_push": {"bypass": {1: others}},
                "owner_only_merge": {"bypass": {2: others}},
                "required_checks": {"drop": "required_status_checks"},
                "governor_approval": {"contexts": ["CI"]},
                "no_force_push": {"drop": "non_fast_forward"},
                "no_deletion": {"drop": "deletion"},
            },
            "bitbucket": {
                "no_direct_push": {"drop": "push"},
                "owner_only_merge": {"drop": "restrict_merges"},
                "required_checks": {"drop": "require_passing_builds_to_merge"},
                "governor_approval": {
                    "drop": "require_default_reviewer_approvals_to_merge"},
                "no_force_push": {"drop": "force"},
                "no_deletion": {"drop": "delete"},
            },
        }
        for host, per_name in cases.items():
            for name, change in per_name.items():
                with self.subTest(host=host, setting=name):
                    self._tidy()
                    self.setUp()              # a fresh world per case
                    self.write_scene()
                    table = self._changed_table(host, change)
                    built = hosts.build(host, fx.Recording(table),
                                        "example/assignment",
                                        owner=fx.OWNER, principal="gov-bot")
                    read = settings.reads(built, self._tracker(),
                                          (("main", "main"),),
                                          tries=1, wait=0.0)
                    verdict = settings.judge(
                        read, project_id="sample.project",
                        done=frozenset({"Closed"}))
                    self.assertFalse(verdict.ok, verdict.read)
                    self.assertEqual(verdict.refused[0].setting, name,
                                     verdict.refused)

    def _tracker(self):
        """The tracker alone (no host, no session): what a settings read needs."""
        import jira_adapter
        return jira_adapter.JiraTrackerAdapter(
            transport=fx.FileScene(self.scene_path),
            blocks_link_config={"name": "is blocked by", "direction": "inward"},
            done_statuses=("Closed",))

    def _changed_table(self, host, change):
        if host == "github":
            # the rules alone decide here: the classic protection would answer
            # the same names beside them and mask the one dropped
            rules = []
            for rule in fx.OWNER_RULES:
                if rule["type"] == change.get("drop"):
                    continue
                one = dict(rule)
                if change.get("contexts") and rule["type"] ==                         "required_status_checks":
                    one["parameters"] = {"required_status_checks":
                                         [{"context": c}
                                          for c in change["contexts"]]}
                rules.append(one)
            table = fx.github_table(rules=rules, protection={})
            bypasses = change.get("bypass") or {}
            root = "https://api.github.com/repos/example/assignment"
            for number in (1, 2, 3, 4, 5):
                answer = bypasses.get(number, fx.BYPASS)
                table[("GET", "%s/rulesets/%d" % (root, number))] = fx.reply(
                    answer)
        else:
            table = dict(fx.bitbucket_table())
            drop = change.get("drop")
            if drop:
                for key, answer in list(table.items()):
                    if "branch-restrictions" in key[1]:
                        body = json.loads(answer.body.decode("utf-8"))
                        body["values"] = [row for row in body["values"]
                                          if row.get("kind") != drop]
                        table[key] = fx.reply(body)
        return table

    def block_for_process(self):
        """The family's block with the objects themselves (a config JSON cannot)."""
        import hashlib
        sha = self.roots.checkout()[1]
        return {"family": "kimi-code", "project": str(self.project),
                "project_sha256": hashlib.sha256(
                    Path(self.project).read_bytes()).hexdigest(),
                "tracker_transport": fx.FileScene(self.scene_path),
                "code_transport": fx.Recording(
                    fx.bitbucket_table(main=sha) if self.bitbucket
                    else fx.github_table(main=sha)),
                "code_credential": fx.credential(),
                "session_root": str(self.host_folder),
                "session_token": str(self.host_folder / "server.token"),
                "code_principal": "gov-bot"}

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
            gov_kit.governor_start(_HERE / "kimi_fixtures.py",
                                   ["--config", path, "--once"]),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", cwd=str(_REPO), env=self.child_env())
        self.guest.append(process)
        marker = self.scene_path.with_suffix(".stalling")
        deadline = time.monotonic() + 120
        while not marker.exists() and process.poll() is None                 and time.monotonic() < deadline:
            time.sleep(0.05)
        stood = [row for row in self.comments() if "bvh:page:" in row["body"]]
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
