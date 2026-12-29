"""S9's property test: the shipped CLI over a state root made by a REAL governor
tick. Seeds and step counts are arguments; every rule is checked after each call.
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import session_import  # noqa: E402
import state_commands  # noqa: E402
import tick  # noqa: E402

STEPS = ("PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING", "VERIFY", "REVIEW",
         "INTEGRATE", "DONE")
STATES = list(state_commands.WORK_STATES)
CONFIG = {
    "schema": "bvh.project-config/v1", "project_id": "proj-fixture",
    "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                "project": "PROJ",
                "statuses": {"workable": ["CODING"], "done": ["DONE"],
                             "held": ["BLOCKED"]}},
    "code": {"host": "fixture-host", "repo": "org/name"},
    "selection": {"keys": ["PROJ-1"]},
    "plan_home": {"kind": "comment", "allowed_authors": ["owner"]},
    "verification": {"trusted_commands": [["make"]], "verify_timeout_s": 600,
                     "stagnation_threshold": 3, "max_dispatches": 3},
    "settings": {"release_refs": ["refs/heads/release/*"]},
    "policy": {},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                    "publish": {"surfaces": ["plan"]}},
}


def call(*args):
    return run_module("ops.py", *args)


def one_seed(seed, count, scratch):
    rng = random.Random(seed)
    roots = gov_kit.Roots()
    roots.migrated_store().close()
    saved_prefix, saved_env = sys.pycache_prefix, os.environ.pop(
        "PYTHONPYCACHEPREFIX", None)
    sys.pycache_prefix = None
    # the anchor is the governor's own setting (WIRE-E): named here, so the
    # tick writes `configured` and the doctor is clean; named nowhere, the
    # governor is "not configured" and that is not clean
    governor = tick.Governor(roots.config(anchor_issue="DEMO-1",
                                          anchor_author="gov-bot"))
    try:
        report = governor.run_tick()
        assert not report.refused, report.refused
    finally:
        governor.close()
        sys.pycache_prefix = saved_prefix
        if saved_env:
            os.environ["PYTHONPYCACHEPREFIX"] = saved_env
    ledger = ledger_module.Ledger.open(roots.db)
    tickets = []
    try:
        conn = ledger.connection()
        session_import.import_bootstrap(
            conn, [{"name": ">> s9/lane-a", "host_session_id": "S-9"}],
            lambda one: {"session_id": one, "name": ">> s9/lane-a"})
        for number in range(count):
            key = "TIKE-%d" % (number + 1)
            state = rng.choice(STATES)
            ledger.create_ticket(conn, key, "fixture",
                                 at="2026-12-25T09:00:00")
            for step in STEPS:
                ledger.advance_ticket(
                    conn, key, step,
                    ledger.current_revision(conn, "ticket", key),
                    at="2026-12-25T09:00:00")
                if step == state:
                    break
            tickets.append((key, state))
        ledger.append(conn, ifc.Event(
            event_id="foreign:%d" % seed, kind="note",
            entity_type="foreign_field", entity_id=str(seed),
            at="2026-12-25T09:10:00", payload={"value": "not ours"}), 0)
    finally:
        ledger.close()
    keys = ",".join(key for key, _ in tickets)
    first = call("next", "--state", str(roots.state), "--db", str(roots.db),
                 "--sid", "S-9", "--tickets", keys)
    assert first.returncode == 0, first.stderr
    answer = json.loads(first.stdout)
    action = answer["action"]
    assert action is not None, answer
    assert action["action"] == state_commands.ACTION_OF[dict(tickets)[action["ticket"]]]
    assert set(action) == {"ticket", "lane", "state", "action", "gated"}
    again = call("next", "--state", str(roots.state), "--db", str(roots.db),
                 "--sid", "S-9", "--tickets", keys)
    assert json.loads(again.stdout) == answer
    status = call("status", "--state", str(roots.state), "--db", str(roots.db))
    assert status.returncode == 0, status.stderr
    body = json.loads(status.stdout)
    states = {one["name"]: one["state"] for one in body["rows"]}
    assert states["last_tick"] == "OK", states
    # the wired tick reads its project's board on the way through (TRK-1 through
    # gov/wiring.py), so the first completed tick records the tracker read: the
    # row is OK here, and NOT_RECORDED is the state of a tick that never ran
    assert states["tracker_read"] == "OK", states
    assert "foreign_field" not in states and "foreign" not in status.stdout
    doctor = call("doctor", "--state", str(roots.state), "--db", str(roots.db))
    # the doctor answers; "clean" is the store's own state, and a governor this
    # young is not clean by design (no usage, no restart, no 429, no probes yet:
    # test_doctor's own first case says so). Exit 0 is the clean store's code.
    assert doctor.returncode in (0, 1), doctor.stderr
    answered = json.loads(doctor.stdout)
    assert answered.get("rows"), answered
    evidence = call("export-evidence", "--state", str(roots.state),
                    "--db", str(roots.db))
    assert evidence.returncode == 0, evidence.stderr
    roots.close()

    # a killed init: the store exists, the record does not; init resumes
    with tempfile.TemporaryDirectory(prefix="s9-init-") as home:
        root = Path(home) / "state"
        root.mkdir()
        config = Path(home) / "config.json"
        config.write_text(json.dumps(CONFIG), encoding="utf-8")
        from state_schema import open_control
        open_control(root / "control.db", create=True).close()
        done = call("init", "--state", str(root), "--config", str(config))
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout)["resumed"] is True
        second = call("init", "--state", str(root), "--config", str(config))
        assert second.returncode == 1
        assert json.loads(second.stdout)["code"] == "already_initialized"

    # an unreadable copy of the store is one typed refusal
    with tempfile.TemporaryDirectory(prefix="s9-bad-") as home:
        root = Path(home) / "state"
        root.mkdir()
        (root / "control.db").write_bytes(b"half a store")
        bad = call("next", "--state", str(root), "--sid", "S-9",
                   "--tickets", "TIKE-1")
        assert bad.returncode == 1
        body = json.loads(bad.stdout)
        assert body["ok"] is False and body["code"]
    return Counter({"seed_ok": 1, "next_ok": 1, "repeat_ok": 1,
                    "status_ok": 1, "doctor_ok": 1, "evidence_ok": 1,
                    "kill_resumed": 1, "kill_refused": 1,
                    "unreadable_ok": 1})


def run(seeds=4, count=3, seed0=2000):
    total = Counter()
    for seed in range(seed0, seed0 + seeds):
        with tempfile.TemporaryDirectory(prefix="s9-prop-") as scratch:
            total.update(one_seed(seed, count, scratch))
    return dict(total)


class Property(unittest.TestCase):
    def test_rules_hold_after_every_step(self):
        seeds = int(os.environ.get("S9_SEEDS", "4"))
        count = int(os.environ.get("S9_COUNT", "3"))
        summary = run(seeds=seeds, count=count)
        self.assertEqual(summary["next_ok"], seeds)
        self.assertEqual(summary["repeat_ok"], seeds)
        self.assertEqual(summary["status_ok"], seeds)
        self.assertEqual(summary["kill_resumed"], seeds)
        self.assertEqual(summary["unreadable_ok"], seeds)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="test_s9_property")
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--count", type=int, default=4)
    parser.add_argument("--seed0", type=int, default=2000)
    args = parser.parse_args(argv)
    summary = run(args.seeds, args.count, args.seed0)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
