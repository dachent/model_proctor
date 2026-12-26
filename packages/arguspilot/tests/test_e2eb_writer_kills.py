#!/usr/bin/env python3
"""S-E2Eb: LED-2#4/LED-4#6 — the bar's approval killed as a real governor process.

The world is the mission's bar world with its code host **in a file**
(`fake_code_host`): every write is saved before its answer is returned and held
for the delay a test arms, so a governor killed inside the write leaves the
object on the platform and its intent open. What the restart then does is read
here, and it is a product fault, not a missing fact:

* the kill lands between the write and its answer: one `governor-bar` check on
  the repaired head, one intent, its result `OUTCOME_UNKNOWN` (one object, sent
  once);
* the restart's lookup **finds** the object (`lookup_by_key` answers
  `kind='approval'`), and the row still cannot be confirmed: `bar/hosts.py`'s
  `_approval_found` returns `body_hash=None`, while `remote_writes` confirms only
  when `(body_hash, kind, target)` equals what it wrote. The settle says "not
  found" for an object the host states, for ever.

So `approval` is **not** moved to measured: the process kill is shown, and what
it shows is that no approval write can ever end CONFIRMED. The smallest repair is
one of two, and it is the lead's to rule:

  * the approval write's body is the text that lands ("the bar approved <key>"),
    so the summary's digest is the write's hash; or
  * `remote_writes`' compare for the `approval` kind does not read a content hash
    (the key, the kind and the target are the identity).

`status_write`, `comment` and `field_write` keep their own named fact (S3-O10
section 1). Red without the fault: the second case turns the lookup off and the
row cannot confirm either, which is what makes the first case's finding a
finding.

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
            "SELECT r.intent_id, r.outcome, i.key, i.state FROM "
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

    def test_no_approval_write_can_end_confirmed_and_that_is_the_fault(self):
        """The fault the kill found: the host states the object, the row cannot.

        `_approval_found` answers no content hash (`body_hash=None`), and the
        writer confirms only on `(body_hash, kind, target)` equality; the settle
        therefore says "not found" for an object `lookup_by_key` returns. Pinned
        so the repair (either of the two in the module docstring) turns it green.
        """
        killed = self.kill_inside_the_write()
        self.assertTrue(killed["landed"], killed)
        settled = self.settled()
        self.assertTrue(settled, "the settle never looked the row up")
        reasons = [str(one.get("reason")) for one in settled]
        self.assertTrue(any("not found" in one for one in reasons),
                        "the lookup never answered: %s" % (reasons,))
        for one in settled:
            self.assertEqual(str(one.get("outcome")), "OUTCOME_UNKNOWN", one)
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(str(rows[0]["state"]), "OUTCOME_UNKNOWN",
                         "an approval write was confirmed after all: the fault "
                         "is repaired and this case must be re-read")
        state = platform_double.load(str(self.path))
        host = hosts.GitHubHost(platform_double.github(state),
                                platform_double.REPO, principal=APP)
        self.assertEqual(host.lookup_by_key(str(rows[0]["key"])).kind,
                         "approval", "the host does state the object")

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
