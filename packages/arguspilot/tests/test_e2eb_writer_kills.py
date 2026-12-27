#!/usr/bin/env python3
"""S-E2Eb + RECEIPT r16: the bar's approval killed as a real governor process.

The world is the mission's bar world with its code host **in a file**
(`fake_code_host`): every write is saved before its answer is returned and held
for the delay a test arms, so a governor killed inside the write leaves the
object on the platform and its intent open. What the restart then does is read
here:

* the kill lands between the write and its answer: one `governor-bar` check on
  the repaired head, one intent, its result `OUTCOME_UNKNOWN` (one object, sent
  once);
* the restart's lookup **finds** the object by its key and states the content
  hash the intent carries (`approval.fact`: the PR, the head, the state), so the
  settle ends the row `CONFIRMED` and sends nothing (`r16`). The control beside
  it takes the key off the summary: the same settle then cannot confirm, which
  is what makes the confirmation the read's own evidence.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_e2eb_writer_kills.py" -v
"""
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import hosts  # noqa: E402
import mission_runner  # noqa: E402
import platform_double  # noqa: E402
import project_config  # noqa: E402

APP = platform_double.APP
BAR = {"account": "gh-app:%s" % APP,
       "bases": [platform_double.BASE_BRANCH],
       "refs": [platform_double.BASE_BRANCH],
       "accounts": {"owner": ["owner-account-1"], "agent": ["agent-bot"],
                    "governor": ["gh-app:%s" % APP]}}
AT = "2026-12-26T00:00:00Z"


class BarKill(unittest.TestCase):
    """One governor process killed inside the bar's approval write."""

    def setUp(self):
        mission, root = mission_runner.load()
        self.world = mission_runner.World(mission, root, host_variant="github")
        self.addCleanup(self.world.close)
        self.world.start_host()
        state, host, number, base_ref = mission_runner._bar_world(
            self.world, "github")
        checkout = mission_runner._bar_repo(self.world, base_ref)
        self.repaired = mission_runner._bar_repair(state, "github", number,
                                                   checkout)
        self.path = self.world.tmp / "code-host.json"
        platform_double.save(state, self.path)
        governor, target = mission_runner._bar_governor(
            self.world, host, base_ref, BAR["account"], "github")
        mission_runner._bar_lane(self.world, governor, target, AT)
        governor.close()
        settings = project_config.validate(
            project_config.load(self.world.mission_dir / "target.json"))
        self.world.config(targets=[{
            "key": "t-bar", "lane": "7", "repo": settings["code"]["repo"],
            "tracker_ticket": mission_runner.BAR_TICKET, "base_ref": base_ref,
            "data_policy": project_config._thaw(settings["data_policy"]),
            "selection": {"keys": [mission_runner.BAR_TICKET]}}],
            bar=BAR, code_host=self.path)

    # -- the pieces ------------------------------------------------------
    def arm(self, seconds):
        Path(platform_double.delay_path(str(self.path))).write_text(
            json.dumps({"seconds": float(seconds)}), encoding="utf-8")

    def disarm(self):
        path = Path(platform_double.delay_path(str(self.path)))
        if path.exists():
            path.unlink()

    def approval_checks(self):
        state = platform_double.load(str(self.path))
        return [one for one in state.checks.get(self.repaired, [])
                if one.get("name") == "governor-bar"]

    def kill_inside_the_write(self):
        """Kill the tick after the check has landed and while its answer waits."""
        self.arm(3.0)
        proc = self.world.spawn_tick()
        deadline = time.time() + 90
        landed = False
        try:
            while time.time() < deadline:
                if self.approval_checks():
                    landed = True
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=30)
        finally:
            self.world.close_proc(proc)
            self.disarm()
        return {"landed": landed, "rc": proc.returncode}

    def rows(self):
        return self.world.rows(
            "SELECT r.intent_id, r.outcome, i.key, i.state, i.body_hash FROM "
            "remote_write_results r JOIN remote_write_intents i "
            "ON i.intent_id = r.intent_id WHERE i.kind='approval'")

    def settled(self):
        out = []
        for _run in range(3):
            report = self.world.tick().get("json") or {}
            body = (report.get("dispatch") or {}).get("settled_writes") or {}
            out.extend(body.get("settled") or ())
        return out

    # -- the cases -------------------------------------------------------
    def test_the_approval_kill_is_one_object_and_the_host_states_it(self):
        """One object, sent once; the restart's own read finds it by its key."""
        killed = self.kill_inside_the_write()
        self.assertTrue(killed["landed"], killed)
        self.assertNotEqual(killed["rc"], 0, killed)
        self.assertEqual(len(self.approval_checks()), 1,
                         "the kill wrote the approval twice")
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(str(rows[0]["outcome"]), "OUTCOME_UNKNOWN", rows)
        settled = self.settled()
        self.assertEqual(len(self.approval_checks()), 1,
                         "the restart wrote a second approval")
        self.assertTrue(all(one.get("sent") is False for one in settled),
                        "a settle sent the write again: %s" % (settled,))
        state = platform_double.load(str(self.path))
        host = hosts.GitHubHost(platform_double.github(state),
                                platform_double.REPO, principal=APP)
        found = host.lookup_by_key(str(rows[0]["key"]))
        self.assertEqual(found.kind, "approval")

    def test_the_restart_confirms_the_approval_the_host_states(self):
        """r16: the kill leaves the object, and the restart's read confirms it.

        The restart's own read states the object and the content hash the intent
        carries (`approval.fact`: the PR, the head, the state), so the settle
        ends the row `CONFIRMED` and sends nothing. Before r16 the row stayed
        `OUTCOME_UNKNOWN` for ever, because the key it looked up was one the
        host could not parse and no hash was ever read.
        """
        killed = self.kill_inside_the_write()
        self.assertTrue(killed["landed"], killed)
        settled = self.settled()
        self.assertTrue(settled, "the settle never looked the row up")
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(str(rows[0]["state"]), "CONFIRMED",
                         "the host states the object and the row stays open")
        self.assertEqual(len(self.approval_checks()), 1,
                         "the restart wrote a second approval")
        self.assertTrue(all(one.get("sent") is False for one in settled),
                        "a settle sent the write again: %s" % (settled,))
        state = platform_double.load(str(self.path))
        host = hosts.GitHubHost(platform_double.github(state),
                                platform_double.REPO, principal=APP)
        found = host.lookup_by_key(str(rows[0]["key"]))
        self.assertEqual(found.kind, "approval")
        self.assertEqual(found.body_hash, str(rows[0]["body_hash"]),
                         "the host's own read states another content")

    def test_the_lookup_off_cannot_confirm_either(self):
        """The red control: with the key off the object, nothing can confirm it."""
        killed = self.kill_inside_the_write()
        self.assertTrue(killed["landed"], killed)
        state = platform_double.load(str(self.path))
        for one in state.checks.get(self.repaired, []):
            if one.get("name") == "governor-bar":
                one["output"] = {"title": "governor-bar", "summary": "no key"}
        platform_double.save(state, self.path)
        self.settled()
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertNotEqual(str(rows[0]["state"]), "CONFIRMED",
                            "a lookup that cannot see the key confirmed it")


if __name__ == "__main__":
    unittest.main()
