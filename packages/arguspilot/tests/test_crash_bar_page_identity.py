#!/usr/bin/env python3
"""A page's identity: the condition, the thing it is about, and its episode.

The clause (plan B2-B4, K1; the outside reader's defects 5, 6, 8 and 10):
*an unaffected pull request never pages again, and a condition that comes back
is a new page*; *one refused page is named once per tick*; *the exit code read
from a handle and the one inferred from the report give the same page*; and
*one timed-out run is one page, whether its process is still running or has
ended*.

The first two nodes run the shipped command (`gov/tick.py --config <file>
--once`) over the kit's durable tracker; the third and the fourth drive the bar's
own tick (the shipped `bar_hook.build` and `Hook.tick`, which is what the command
calls) because the tick's public JSON omits the bar's answer and a run's handle
lives in one process only.

Run: python -m unittest test_crash_bar_page_identity -v
"""
import json
import subprocess
import sys
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_bar_pages as pages  # noqa: E402
import test_crash_governor_kit as kit  # noqa: E402
import test_crash_train_marker as marker  # noqa: E402

import interfaces as ifc  # noqa: E402
import train as train_module  # noqa: E402

#: The base the bar judges in these nodes.
BASE = pages.BASE
#: A head the platform double knows, and one it does not.
HEAD = pages.HEAD
OTHER = pages.OTHER
#: The instants the far side states.
EARLY = pages.EARLY
NEWS = pages.NEWS


class IdentityWorld(pages.PagesWorld):
    """The page world, with the withdrawals and the run's marker in reach."""

    def seed_bar(self, **bar):
        return self.seed(**bar)

    def withdraw(self, entries):
        """The withdrawals an earlier tick queued: (number, head, code).

        The state file is **edited**, not replaced: what the last tick saved
        beside the queue (its `seen` set, its read bound) is the hook's memory and
        a fixture that dropped it would be testing a governor with amnesia.
        """
        path = Path(self.roots.state) / "bar-drift.json"
        body = {}
        if path.is_file():
            try:
                body = json.loads(path.read_text(encoding="utf-8-sig"))
            except ValueError:
                body = {}
        bar = body.get("bar") or {}
        bar["pending_revokes"] = [list(one) for one in entries]
        body["bar"] = bar
        body.setdefault("drift", {})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
        return path


class Episodes(unittest.TestCase):
    """Defect 5: one thing's cure is not every page of that condition."""

    def test_a_cure_ends_one_things_episode_and_a_return_is_a_new_page(self):
        world = IdentityWorld()
        self.addCleanup(world.close)
        world.withdraw([(1, OTHER, "approval_missing"),
                        (2, OTHER, "approval_missing")])
        first = world.tick_once()
        self.assertEqual(first["returncode"], 0, "the tick did not finish: %s"
                         % (first["stderr"][-1500:],))
        self.assertEqual(len(world.pages("revoke_failed")), 2,
                         "the two withdrawals did not page: %r"
                         % ([one.get("key") for one in world.pages()],))
        # one withdrawal is answered, the other stands: PR 1's condition is cured
        # and PR 2's is not
        world.withdraw([(2, OTHER, "approval_missing")])
        second = world.tick_once()
        self.assertEqual(second["returncode"], 0, "the tick did not finish: %s"
                         % (second["stderr"][-1500:],))
        after_cure = [one.get("key") for one in world.pages("revoke_failed")]
        self.assertEqual(len(after_cure), 2,
                         "the cure of one withdrawal paged the other: %r"
                         % (after_cure,))
        # and it comes back: that is a new page, and only for it
        world.withdraw([(1, OTHER, "approval_missing"),
                        (2, OTHER, "approval_missing")])
        third = world.tick_once()
        self.assertEqual(third["returncode"], 0, "the tick did not finish: %s"
                         % (third["stderr"][-1500:],))
        keys = [one.get("key") for one in world.pages("revoke_failed")]
        self.assertEqual(len(keys), 3,
                         "the returned withdrawal is not a new page, or an "
                         "unaffected one paged again: %r" % (keys,))
        self.assertEqual(len(set(keys)), 3,
                         "two pages carry one key: %r" % (keys,))


class Refused(unittest.TestCase):
    """Defect 6: one refused page is named once in one tick's report."""

    def test_one_identity_is_named_once_per_tick(self):
        world = IdentityWorld()
        self.addCleanup(world.close)
        # two heads of one pull request: two queued withdrawals, one condition
        world.withdraw([(1, OTHER, "approval_missing"),
                        (1, "b" * 40, "approval_missing")])
        body = world.config_body()
        body["page_ticket"] = "NOSUCH-1"      # a ticket the tracker does not hold
        world.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                     encoding="utf-8")
        note = world.tick_once()
        self.assertEqual(note["returncode"], 0, "the tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        named = [one for one in (note.get("report") or {}).get("named") or []
                 if isinstance(one, dict) and one.get("call") == "page"]
        keys = [str(one.get("key") or "") for one in named]
        self.assertTrue(keys, "the refused page is named in no report: %r"
                        % ((note.get("report") or {}).get("named"),))
        self.assertEqual(len(keys), len(set(keys)),
                         "one refused page is named %d times in one tick: %r"
                         % (len(keys), keys))
        self.assertEqual(len(keys), 1,
                         "the two heads of one pull request are two pages: %r"
                         % (keys,))


class SameRun(unittest.TestCase):
    """Defects 8 and 10: one run's failure is one page, however it is read."""

    def world(self):
        world = marker.MarkerWorld()
        self.addCleanup(world.close)
        return world

    def refused_run(self, world):
        """The shipped starter with the lease held: a run that refuses at once."""
        world.hold_the_lease()
        proc = world.end_a_run()
        self.assertNotEqual(proc.returncode, 0,
                            "the run did not refuse: %r" % (proc.returncode,))
        return proc

    def hook(self, world):
        """The bar's own hook, built the way the tick builds it."""
        import bar_hook
        import tick
        holder = types.SimpleNamespace()
        holder.governor = tick.Governor(world.config_body())
        self.addCleanup(holder.governor.close)
        holder.hook = bar_hook.build(
            world.config_body(), host=holder.governor.code_host,
            writer=holder.governor.writer(), state_root=holder.governor.state,
            gate=holder.governor.gate(), page=holder.governor._bar_page(),
            posted=holder.governor._bar_posted(),
            conn=holder.governor._store().connection(),
            ledger=holder.governor._ledger, repository=holder.governor.repo)
        return holder

    def tick(self, holder, label="the bar's tick"):
        report = types.SimpleNamespace(named=[], conditions_blind=[])
        return holder.hook.tick(holder.governor, report), report

    def test_the_exit_read_and_the_exit_inferred_make_one_page(self):
        world = self.world()
        run = self.refused_run(world)
        marker_path = Path(world.roots.state) / "train-run.json"
        self.assertTrue(marker_path.is_file(), "the refused run left no marker")
        kept = marker_path.read_bytes()

        holder = self.hook(world)
        out, _report = self.tick(holder)
        held = out.get("train") or {}
        self.assertEqual((held.get("refused") or {}).get("code"), "train_failed",
                         "the bar did not read the run as failed: %r (refused %r)"
                         % (held, out.get("refused")))
        delivered = world.pages("train_failed")
        self.assertEqual(len(delivered), 1,
                         "the failed run did not page: %r"
                         % ([one.get("key") for one in world.pages()],))

        # the same run again, this time with the child's own exit held: the
        # window this process has a handle for is the same failure
        marker_path.write_bytes(kept)
        holder.hook._train_proc = run
        out, _report = self.tick(holder)
        self.assertEqual((out.get("train") or {}).get("exit"), 2,
                         "the second read holds no exit: %r" % (out.get("train"),))
        self.assertEqual([one["id"] for one in world.pages("train_failed")],
                         [one["id"] for one in delivered],
                         "the same failure is a second page when its exit is "
                         "read from the handle: %r"
                         % ([one.get("key") for one in world.pages()],))

    def test_one_timed_out_run_is_one_page_until_it_ends(self):
        world = self.world()
        sleeper = subprocess.Popen([sys.executable, "-c",
                                    "import time; time.sleep(120)"])
        self.addCleanup(sleeper.kill)
        marker_path = Path(world.roots.state) / "train-run.json"
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        state_root = str(world.roots.state)
        report_path = str(Path(state_root) / train_module.report_name(1.0))
        Path(report_path).write_bytes(b"")
        marker_path.write_text(json.dumps({
            "pid": int(sleeper.pid),
            "created_at": ifc.process_creation_time(int(sleeper.pid)),
            "started_at": float(__import__("time").time()) - 900.0,
            "timeout_s": 300.0, "report": report_path,
            "stderr": str(Path(state_root) / "train-report.err")}),
            encoding="utf-8")
        holder = self.hook(world)
        out, _report = self.tick(holder)
        held = out.get("train") or {}
        self.assertEqual((held.get("refused") or {}).get("code"),
                         "train_timeout",
                         "the timed-out run was not held: %r" % (held,))
        first = world.pages("train_timeout")
        self.assertEqual(len(first), 1,
                         "the timed-out run did not page: %r"
                         % ([one.get("key") for one in world.pages()],))
        sleeper.kill()
        sleeper.wait(timeout=60)
        holder.hook._train_proc = sleeper
        out, _report = self.tick(holder)
        self.assertEqual(len(world.pages("train_timeout")), 1,
                         "the run's end made a second page for one timeout: %r"
                         % ([one.get("key") for one in world.pages()],))


if __name__ == "__main__":
    unittest.main()
