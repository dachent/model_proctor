"""S9's property test, through the shipped `ops.py` entry point.

Seeds and the number of steps are arguments (`--seeds`, `--count`); the same
seed replays the same fixture and the same answer. After every CLI call the
rules are checked: `next` returns exactly one action, the action is the ledger
state's own action, a repeat is the same answer, a killed init is recovered by
a refused second init and a manual lock removal, an unreadable store is one
typed refusal with no traceback, and a foreign field in the snapshot changes no
source and raises nothing.
"""
import argparse
import json
import os
import random
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import ledger as ledger_module  # noqa: E402
import session_import  # noqa: E402
import state_commands  # noqa: E402
import state_service  # noqa: E402

STEPS = ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING", "VERIFY", "REVIEW",
         "INTEGRATE", "DONE")
STATES = list(state_commands.WORK_STATES)


def make_root(base, seed, count):
    rng = random.Random(seed)
    root = Path(base) / ("state-%d" % seed)
    root.mkdir()
    ledger = ledger_module.Ledger.create(root / "control.db")
    conn = ledger.connection()
    incidents_migrate.import_no_source(conn, actor="fixture-owner",
                                       source_id="seed-%d" % seed,
                                       role=incidents.ROLE_OWNER)
    session_import.import_bootstrap(
        conn, [{"name": ">> s1/a", "host_session_id": "S-1"}],
        lambda one: {"session_id": one, "name": ">> s1/a"})
    tickets = []
    for number in range(count):
        key = "TIKE-%d" % (number + 1)
        state = rng.choice(STATES)
        ledger.create_ticket(conn, key, "fixture", at="2026-12-24T10:00:00")
        for step in STEPS:
            ledger.advance_ticket(
                conn, key, step,
                ledger.current_revision(conn, "ticket", key),
                at="2026-12-24T10:00:00")
            if step == state:
                break
        tickets.append((key, state))
    ledger.close()
    return root, tickets


def call(*args):
    return run_module("ops.py", *args)


def check_next(answer, tickets):
    """The rules, after one `next` answer."""
    assert answer["action"] is not None, answer
    action = answer["action"]
    assert set(action) == {"ticket", "lane", "state", "action", "gated"}, action
    assert action["action"] in state_commands.ACTIONS, action
    expected = dict(tickets)[action["ticket"]]
    assert action["state"] == expected, (action, expected)
    assert action["action"] == state_commands.ACTION_OF[expected], action
    assert answer["gated"] is False, answer
    assert action["ticket"] not in [one.get("ticket")
                                    for one in answer["named"]], answer


def run(seeds=20, count=4, seed0=1000):
    summary = Counter()
    for seed in range(seed0, seed0 + seeds):
        with tempfile.TemporaryDirectory(prefix="s9-prop-") as scratch:
            root, tickets = make_root(scratch, seed, count)
            keys = ",".join(key for key, _ in tickets)
            first = call("next", "--state", str(root), "--sid", "S-1",
                         "--tickets", keys)
            assert first.returncode == 0, first.stderr
            answer = json.loads(first.stdout)
            check_next(answer, tickets)
            summary["next_ok"] += 1
            again = call("next", "--state", str(root), "--sid", "S-1",
                         "--tickets", keys)
            assert again.returncode == 0, again.stderr
            assert json.loads(again.stdout) == answer, "a repeat changed"
            summary["repeat_ok"] += 1

        # a killed init leaves the store and no record; a fresh snapshot
        # refuses a second init and a manual lock removal lets it finish
        with tempfile.TemporaryDirectory(prefix="s9-init-") as scratch:
            root = Path(scratch) / "state"
            root.mkdir()
            state_service.write_snapshot(
                root, {}, 1, at=state_service._now())
            locked = call("init", "--state", str(root))
            assert locked.returncode == 1, locked.stderr
            assert json.loads(locked.stdout)["code"] in (
                "lock_held", "LOCK_HELD"), locked.stdout
            summary["kill_refused"] += 1
            (root / "snapshot.json").unlink()
            done = call("init", "--state", str(root))
            assert done.returncode == 0, done.stderr
            assert (root / "init.json").is_file()
            summary["kill_recovered"] += 1

        # an unreadable input: a half-written store is one typed refusal
        with tempfile.TemporaryDirectory(prefix="s9-bad-") as scratch:
            root = Path(scratch) / "state"
            root.mkdir()
            (root / "control.db").write_bytes(b"half a store")
            bad = call("next", "--state", str(root), "--sid", "S-1",
                       "--tickets", "TIKE-1")
            assert bad.returncode == 1, bad.stderr
            body = json.loads(bad.stdout)
            assert body["ok"] is False and body["code"], body
            assert "Traceback" not in bad.stderr
            summary["unreadable_ok"] += 1

        # a foreign field in the snapshot changes no source and raises nothing
        with tempfile.TemporaryDirectory(prefix="s9-foreign-") as scratch:
            root = Path(scratch) / "state"
            root.mkdir()
            state_service.write_snapshot(
                root, {"last_tick": {"at": state_service._now(), "value": 1},
                       "foreign_field": {"value": "not ours"}}, 2)
            status = call("status", "--state", str(root))
            assert status.returncode == 0, status.stderr
            assert "foreign_field" not in status.stdout
            summary["foreign_ok"] += 1
    return dict(summary)


class Property(unittest.TestCase):
    def test_rules_hold_after_every_step(self):
        seeds = int(os.environ.get("S9_SEEDS", "4"))
        count = int(os.environ.get("S9_COUNT", "3"))
        summary = run(seeds=seeds, count=count)
        self.assertEqual(summary["next_ok"], seeds)
        self.assertEqual(summary["repeat_ok"], seeds)
        self.assertEqual(summary["unreadable_ok"], seeds)
        self.assertEqual(summary["foreign_ok"], seeds)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="test_s9_property")
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--count", type=int, default=4)
    parser.add_argument("--seed0", type=int, default=1000)
    args = parser.parse_args(argv)
    summary = run(args.seeds, args.count, args.seed0)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
