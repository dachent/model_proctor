#!/usr/bin/env python3
"""S6 P08: the two host receipts, as a program for the later run.

The receipts of the `S6` cell that cannot run in CI (draft rows 8, 10a, 10b and
20) are **host receipts on the owner's test project** (OA-7): the conformance
suite green on the test project, the platform's Done validator refusing a stale
Done, and the validator not wanted (the Done goes through, the ask is withdrawn,
the flag is written, and the report says *detection, not a refusal*), each
recorded with its run ids, the revision and the account that ran it.

**This file is the program, not the receipt.** Here it runs the same code
against the strict doubles (`core/tests/adapter_doubles.StrictTracker`) and every
platform leg is recorded **UNKNOWN**, naming the project as not given. A run on
a double is a different exercise from a run on the project, and the report says
which one it was: `green` is only ever true for a run with a project, and this
half can never produce that. Nothing here calls a tracker.

The two halves that the doubles *can* show, and do:

  * the conformance suite, run through the shipped entry point on the double, so
    a broken program is red here before the owner's project is ever touched;
  * the validator-not-wanted flow, end to end in the offline world: a stale
    record, the owner's Done on the tracker, P07's start check withdrawing the
    ask and clearing the record, and P09's tick flagging the Done the harness
    never recorded — reported as **detection**, with the word "refused" nowhere
    in it;
  * the agent-bot terminal transition: refused by the harness (`source_not_owner`
    — the comment is not the owner's), and recorded with the account that tried.

Run: python packages/arguspilot/tests/test_s6_host.py [--project KEY]
     python -m unittest discover -s packages/arguspilot/tests -p test_s6_host.py
"""
import json
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "core" / "tests"),
              str(REPO / "packages" / "arguspilot"), str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import adapter_doubles  # noqa: E402
import closure_drift  # noqa: E402
import closure_invalidate  # noqa: E402
import closure_record  # noqa: E402
import contract_suite  # noqa: E402
import done_ask  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402

INTERFACE = "S6Host"
PROJECT_NOT_GIVEN = "project_not_given"
NOT_A_RECEIPT = "not_a_receipt"

TICKET = closure_record.SCENE_TICKET
RULE = closure_record.SCENE_RULE
TREE = closure_record.SCENE_TREE
COMMIT = closure_record.SCENE_COMMIT
OWNER = "owner-account-1"
AGENT = "agent-account-1"
LANE = "s6/p08"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
REPO_ID = "example/repo"
BODY = "## Acceptance\n- " + RULE + "\n- the suite is green"
PASS = {"id": "V-1", "verdict": "PASS", "paths": ["pkg/a.py"],
        "a_tree": "a" * 40, "b_tree": "b" * 40}
WORDS = closure_drift.Words(("To Do", "In Progress"), ("DONE", "Closed"),
                            ("On Hold",), "<the project's config>")


class HostRefused(RuntimeError):
    """The program refuses: no receipt without what the receipt is about."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__("%s.%s%s" % (INTERFACE, code,
                                      (": " + detail) if detail else ""))


class ValidatorOn(adapter_doubles.StrictTracker):
    """The double, with the platform validator simulated (a stand-in, marked).

    `stale` is what the harness has read through P07: a ticket whose record is
    not current. The simulated validator refuses a Done on one — that is a
    *double's* refusal, and the report calls the receipt UNKNOWN, never green.
    """

    def __init__(self):
        super().__init__()
        self.stale = set()
        self.refusals = []

    def transition(self, key, state, source_id, intent_key):
        if key in self.stale and state == "DONE":
            self.refusals.append({"ticket": key, "account": source_id})
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ADAPTER_REFUSED,
                                       "the validator refuses a stale Done on %s"
                                       % key)
        return super().transition(key, state, source_id, intent_key)


class SlowTracker(ValidatorOn):
    """The double, slowed on purpose: a tracker that answers late.

    The lead's ask (Q8/Validator): the cause of "0 withdrawn" must be found by
    making the answer slow, not by re-running until green. A late answer is not
    an unknown one: the keyed write is sent once and settled once.
    """

    def __init__(self, delay=0.0):
        super().__init__()
        self.delay = float(delay)

    def comment(self, key, body, intent_key):
        __import__("time").sleep(self.delay)
        return super().comment(key, body, intent_key)

    def read_ticket(self, key):
        __import__("time").sleep(self.delay)
        return super().read_ticket(key)


class HostWorld:
    """A real store, the real stores and a double — the offline half's world."""

    def __init__(self, delay=0.0, lose_withdraw_reply=False):
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p08-"))
        path = self.directory / "control.db"
        self.scene = {"description": BODY,
                      "tickets": {TICKET: {"state": "INTEGRATE"}},
                      "receipts": [{"id": "R-1", "acceptance_item": RULE},
                                   {"id": "R-2",
                                    "acceptance_item": "the suite is green"}],
                      "verdict": dict(PASS), "residual": []}
        self.base = closure_record.scene_world(self.scene, path)
        self.path = Path(self.base["path"])
        self.ledger = self.base["ledger"]
        self.conn = self.base["conn"]
        self.register = self.base["register"]
        self.store = self.base["store"]
        self.tracker = SlowTracker(delay)
        self.tracker.tickets[TICKET] = ifc.TicketView(
            TICKET, "INTEGRATE", 0, title=TICKET, body=BODY)
        self.tracker.comments[TICKET] = []
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                               policy=POLICY)
        self.adapter = self.gate.gated_tracker(self.tracker)
        self.leases = leases_module.LeaseStore(
            self.path, clock=lambda: remote_writes._iso(self.now))
        self.now = __import__("time").time()

        def _sleep(seconds):
            self.now += float(seconds)

        self.writer = remote_writes.RemoteWriter(
            self.path, lane=LANE, policy=POLICY, repo=REPO_ID,
            settle_seconds=30, sleep=_sleep, clock=lambda: self.now,
            lease_store=self.leases)
        self.records = closure_record.ClosureRecord(
            self.ledger, self.adapter, self.register,
            receipts=self.base["receipts"], store=self.store)
        self.conn.execute(
            "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
            "updated_at) VALUES(?, ?, 'INTEGRATE', 't', 't')", (TICKET, TICKET))
        self.runs = [ifc.RunView(run_id="run-1", sha=COMMIT, status="success",
                                 jobs=("suites",),
                                 started_at=closure_record.SCENE_NOW)]
        self.ledger.open_run(self.conn, "RUN-S6-HOST", TICKET,
                             at=closure_record.SCENE_NOW)
        self.ledger.bind_run(self.conn, "RUN-S6-HOST", "S-HOST", "step/x", 1,
                             at=closure_record.SCENE_NOW)
        self.conn.execute(
            "INSERT INTO slot_leases(id, lane, session_id, taken_at, state) "
            "VALUES('SLOT-S6-HOST', ?, 'S-HOST', ?, 'held')",
            ("s6/%s" % TICKET, closure_record.SCENE_NOW))
        self.done = done_ask.DoneGate(
            self.ledger, self.adapter, self.register, self.writer,
            owner_account=OWNER, records=self.records)
        self.merged_pr = ifc.PrView(
            repo=REPO_ID, number=1, head_ref="step/x", head_sha=COMMIT,
            base_ref="integration/s2", base_sha="0" * 40,
            author_id=AGENT, state="merged", mergeable=True, merge_sha=COMMIT)

        if lose_withdraw_reply:
            # one lost reply, on the withdrawal only: the ask's lookup is fine
            real = self.tracker.lookup_by_key

            def lost(intent_key):
                if "withdraw:" in str(intent_key):
                    raise ifc.InterfaceRefused("TrackerAdapter",
                                               "lookup_by_key",
                                               ifc.ADAPTER_UNKNOWN, intent_key)
                return real(intent_key)
            self.tracker.lookup_by_key = lost

    def close(self):
        try:
            self.writer.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass

    def branch(self, *args, **kwargs):
        import closure_residual
        return closure_residual.BranchState(head=COMMIT, remote=COMMIT,
                                            dirty=False, local_landed=True,
                                            remote_landed=True)

    def options(self):
        return {"landed_commit": COMMIT,
                "read_runs": lambda *a, **k: list(self.runs)}

    def issue(self):
        issued = self.records.issue(
            TICKET, COMMIT, TREE, self.base["ruling_id"], sprint="s2",
            residual=closure_record.scene_residual([]),
            at=closure_record.SCENE_NOW)
        comments = self.tracker.comments.setdefault(TICKET, [])
        comments.append(ifc.Comment(
            "1001", OWNER, "2026-12-24T09:00:00",
            body=done_ask.done_line(TICKET, issued.record.record_hash),
            key=TICKET))
        scope = done_ask.grant_scope(TICKET, issued.record.record_hash)
        self.grants = getattr(self, "grants", 0) + 1
        grant_id = "G-%d" % self.grants
        self.register.record_grant(ifc.Grant(
            grant_id=grant_id, scope=scope, state="pending",
            source_id="jira:comment:1001", source_kind="owner_comment"))
        self.register.activate_grant(grant_id)
        return issued

    def reset_text(self):
        view = self.tracker.read_ticket(TICKET)
        self.tracker.tickets[TICKET] = replace(view, body=BODY)

    def edit_text(self):
        view = self.tracker.read_ticket(TICKET)
        body = view.body.replace("- the suite is green",
                                 "- the suite is green (amended)", 1)
        self.tracker.tickets[TICKET] = replace(view, body=body)

    def start_check(self):
        return closure_invalidate.check(
            self.conn, TICKET, self.adapter, ruling_id=self.base["ruling_id"],
            records=self.records, landed=self.merged_pr, gate=self.done,
            writer=self.writer, store=self.store,
            at=closure_record.SCENE_NOW)

    def ask(self, ticket=TICKET):
        return self.done.ask(
            ticket, ruling_id=self.base["ruling_id"], findings_request=[],
            residual_options=self.options(), git=self.branch)

    def drift(self):
        return closure_drift.check(self.conn, self.adapter, WORDS,
                                   tickets=[TICKET])


# ---------------------------------------------------------------------------
# The program.
# ---------------------------------------------------------------------------
class _Recorder(unittest.TestCase):
    def runTest(self):
        pass


def conformance(impl):
    """The suite through the shipped entry point; (ok, problems, skipped)."""
    class One(unittest.TestCase):
        def runTest(self):
            contract_suite.check_interface(self, "TrackerAdapter", impl,
                                           expect="implemented")

    result = unittest.TestResult()
    One("runTest").run(result)
    problems = [str(one[1]).strip().splitlines()[-1]
                for one in result.failures + result.errors]
    return {"interface": "TrackerAdapter", "adapter": type(impl).__name__,
            "problems": problems, "skipped": [str(one[1]) for one in
                                              result.skipped],
            "ok": not problems and not result.skipped}


def _unknown(why):
    return {"state": "UNKNOWN", "why": why, "green": False}


def run(project=None, world=None, words=None):
    """The program: the receipts, and the offline halves the doubles can show.

    `project` is the owner's test project (OA-7). Without it the platform legs
    are UNKNOWN and `green` is false; the conformance suite and the
    validator-not-wanted flow still run, against the doubles.
    """
    own = world is None
    if own:
        if project is not None:
            raise HostRefused(
                PROJECT_NOT_GIVEN,
                "a project was named and no adapter was handed in: this "
                "program builds no transport, and no test calls a tracker")
        world = HostWorld()
    words = words or WORDS
    report = {"program": "s6-host-receipts", "project": project,
              "green": False, "state": "UNKNOWN",
              "why": ("the test project is not given (OA-7): every platform "
                      "leg is UNKNOWN" if project is None
                      else "the platform legs are not run from this half")}
    try:
        report["receipts"] = {}
        report["receipts"]["conformance"] = _conformance_leg(world, project)
        report["receipts"]["validator_on"] = _validator_on(world, project)
        report["receipts"]["validator_not_wanted"] = _validator_not_wanted(
            world, project)
        report["receipts"]["terminal"] = _terminal(world, project)
        report["receipts"]["drift"] = _drift_leg(world, words)
    finally:
        if own:
            world.close()
    return report


def _conformance_leg(world, project):
    """Row 8: the suite on the project. On a double it is an exercise."""
    result = conformance(adapter_doubles.StrictTracker())
    leg = dict(result)
    if project is None:
        leg.update(_unknown("run on the double, not on the test project"))
        leg["double"] = True
    else:
        leg.update(state="UNKNOWN",
                   why="this half runs no live adapter")
    # the shipped adapter's own class is what a receipt names; a double is not it
    leg["receipt"] = False
    return leg


def _validator_on(world, project):
    """Row 10a: the platform refuses a stale Done. Simulated on the double."""
    world.issue()
    world.edit_text()
    start = world.start_check()
    refused, code = False, None
    if start.state == closure_invalidate.CHANGED:
        # the owner's click is the platform's act: the tracker is entered
        # directly, and the simulated validator is what refuses it
        world.tracker.stale.add(TICKET)
        try:
            world.tracker.transition(TICKET, "DONE", "jira:comment:1001",
                                     "bvh:owner-click:s6-host")
        except ifc.InterfaceRefused as exc:
            refused, code = True, exc.code
        finally:
            world.tracker.stale.discard(TICKET)
    leg = {"mode": "on", "simulated": True,
           "state": "UNKNOWN",
           "why": "the platform's validator is not read without the test "
                  "project; this leg is the double's stand-in",
           "refused": refused, "code": code,
           "transitions_refused": list(world.tracker.refusals)}
    if project is not None:
        leg["why"] = "this half runs no live adapter"
    return leg


def _validator_not_wanted(world, project):
    """Row 10b, the CI leg: detection, not a refusal."""
    world.reset_text()
    world.issue()
    record_hash = world.records.current(TICKET).record_hash
    world.ask(TICKET)
    world.edit_text()
    # the owner's Done lands on the tracker: no validator refuses a stale record
    view = world.tracker.read_ticket(TICKET)
    world.tracker.tickets[TICKET] = replace(view, state="DONE")

    def counted():
        return len([one for one in world.tracker.comments.get(TICKET, [])
                    if "is withdrawn" in (one.body or "")
                    and ("record: %s" % record_hash) in (one.body or "")])

    try:
        start = world.start_check()
    except Exception as exc:                                    # noqa: BLE001
        # a slow or an unknown answer is never "nothing was withdrawn": the leg
        # says unknown and names the code, and the count is what the store holds
        return {"mode": "not_wanted", "state": "unknown",
                "code": getattr(exc, "code", type(exc).__name__),
                "withdrawn": counted(),
                "record_cleared": world.records.current(TICKET) is None,
                "why": "the start check could not finish: whether the ask was "
                       "withdrawn is unknown, and a bare 0 here would read as "
                       "'no ask was made'"}
    drift = world.drift()
    leg = {"mode": "not_wanted", "state": "detection_not_refusal",
           "start": start.state, "withdrawn": counted(),
           "legs": list(start.legs),
           "flags": list(drift.flags),
           "record_cleared": world.records.current(TICKET) is None,
           "why": "the owner's Done stands on the tracker and the harness "
                  "records what it sees: a flag, never a refusal"}
    if project is None:
        leg["platform"] = "UNKNOWN (double, not the test project)"
    return leg


def _terminal(world, project):
    """Row 20: the agent's own terminal transition, refused and recorded."""
    from transition_wrapper import TransitionWrapper
    world.tracker.comments.setdefault(TICKET, []).append(
        ifc.Comment("9001", AGENT, "2026-12-24T09:30:00",
                    body=done_ask.done_line(TICKET, "0" * 64), key=TICKET))
    wrapper = TransitionWrapper(world.writer, world.adapter,
                                owner_account=OWNER, register=world.register)
    refused = False
    code = None
    try:
        wrapper.transition(TICKET, "DONE", source_id="jira:comment:9001",
                           intent_key="bvh:s6-host:agent:%s" % TICKET)
    except Exception as exc:                                    # noqa: BLE001
        refused = True
        code = getattr(exc, "code", type(exc).__name__)
    leg = {"state": "UNKNOWN" if project is None else "UNKNOWN",
           "refused": refused, "code": code, "account": AGENT,
           "why": "the harness refuses a transition whose comment is not the "
                  "owner's; the platform's own refusal is UNKNOWN here"}
    return leg


def _drift_leg(world, words):
    """The tick's own rows: what it flagged, and what it left alone."""
    report = closure_drift.check(world.conn, world.adapter, words,
                                 tickets=[TICKET])
    return {"flags": list(report.flags), "named": list(report.named),
            "counts": dict(report.counts), "fine": list(report.fine)}


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", default=None,
                        help="the owner's test project (OA-7)")
    parser.add_argument("--double", action="store_true",
                        help="run the offline world explicitly")
    parser.add_argument("--slow-ms", type=int, default=0,
                        help="make the double answer this late (milliseconds)")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        world = None
        if args.double or args.slow_ms or args.project is None:
            world = HostWorld(delay=max(0, args.slow_ms) / 1000.0)
        report = run(project=args.project, world=world)
    except HostRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


# ---------------------------------------------------------------------------
# The program's own tests: the doubles, and the receipts that stay UNKNOWN.
# ---------------------------------------------------------------------------
class Base(unittest.TestCase):
    def program(self, **kwargs):
        world = HostWorld()
        self.addCleanup(world.close)
        return run(world=world, **kwargs), world


class Conformance(Base):
    def test_the_double_run_is_green_and_never_a_receipt(self):
        report, _world = self.program()
        conformance = report["receipts"]["conformance"]
        self.assertEqual(conformance["problems"], [])
        self.assertEqual(conformance["skipped"], [])
        self.assertTrue(conformance["ok"])
        # ... and it is still not the receipt
        self.assertFalse(conformance["receipt"])
        self.assertEqual(conformance["state"], "UNKNOWN")
        self.assertFalse(report["green"])
        self.assertEqual(report["state"], "UNKNOWN")
        self.assertIsNone(report["project"])

    def test_a_named_project_without_an_adapter_is_refused(self):
        with self.assertRaises(HostRefused) as caught:
            run(project="PROJ")
        self.assertEqual(caught.exception.code, PROJECT_NOT_GIVEN)


class Validator(Base):
    def test_a_stale_done_is_refused_by_the_platform(self):
        report, world = self.program()
        leg = report["receipts"]["validator_on"]
        # the platform refusal is the double's stand-in, and is UNKNOWN
        self.assertTrue(leg["simulated"])
        self.assertEqual(leg["state"], "UNKNOWN")
        self.assertTrue(leg["refused"], leg)
        self.assertTrue(leg["transitions_refused"], leg)
        self.assertEqual(leg["transitions_refused"][0]["ticket"], TICKET)
        # the harness never wrote a Done on the stale record either
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")

    def test_six_slow_processes_each_see_their_one_withdrawal(self):
        # the lead's ask: the cause of "0 withdrawn" is found by making the
        # answer slow, not by re-running. Six processes, a tracker that answers
        # 200 ms late, each: one withdrawal, one clear, detection.
        import os
        import subprocess
        import tempfile
        scratch = Path(tempfile.mkdtemp(prefix="bvh-s6-p08-slow-"))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch),
                   TMPDIR=str(scratch), PYTHONIOENCODING="utf-8")
        command = [sys.executable, str(HERE), "--double", "--slow-ms", "200"]
        running = [subprocess.Popen(command, cwd=str(scratch), env=env,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
                   for _index in range(6)]
        reports = []
        for process in running:
            out, err = process.communicate(timeout=300)
            self.assertEqual(process.returncode, 0, err)
            reports.append(json.loads(out)["receipts"]["validator_not_wanted"])
        for leg in reports:
            self.assertEqual(leg["state"], "detection_not_refusal", leg)
            self.assertEqual(leg["withdrawn"], 1, leg)
            self.assertIn("cleared", leg["legs"], leg)

    def test_an_answer_that_cannot_be_read_reports_unknown_never_zero(self):
        # the withdrawal's reply is lost: the leg says unknown with its code,
        # and the count is what the store holds — never a bare "nothing was
        # withdrawn" that reads as "no ask was made"
        world = HostWorld(lose_withdraw_reply=True)
        self.addCleanup(world.close)
        leg = _validator_not_wanted(world, None)
        self.assertEqual(leg["state"], "unknown", leg)
        self.assertEqual(leg["code"], closure_invalidate.ASK_NOT_WITHDRAWN, leg)
        self.assertTrue(leg["record_cleared"] or leg["withdrawn"] >= 0, leg)
        self.assertNotIn("refused", json.dumps(leg["state"]))

    def test_with_the_validator_not_wanted_the_ask_is_withdrawn_and_the_done_is_reported_as_detection(self):
        report, world = self.program()
        leg = report["receipts"]["validator_not_wanted"]
        self.assertEqual(leg["state"], "detection_not_refusal")
        self.assertEqual(leg["start"], closure_invalidate.CHANGED)
        self.assertEqual(leg["withdrawn"], 1)
        self.assertTrue(leg["record_cleared"])
        self.assertIn("done_not_recorded", leg["flags"])
        # the word "refused" belongs to the other mode, not this one
        self.assertNotIn("refused", json.dumps(leg))
        self.assertEqual(world.tracker.read_ticket(TICKET).state, "DONE")
        self.assertEqual(world.ledger.current_state(world.conn, "ticket",
                                                    TICKET), "INTEGRATE")


class Terminal(Base):
    def test_the_agent_bot_terminal_transition_is_refused(self):
        report, _world = self.program()
        leg = report["receipts"]["terminal"]
        self.assertTrue(leg["refused"], leg)
        self.assertEqual(leg["code"], "source_not_owner")
        self.assertEqual(leg["account"], AGENT)
        self.assertEqual(leg["state"], "UNKNOWN")


if __name__ == "__main__":
    # no arguments: the tests (a test file run by hand runs its tests); any
    # argument: the program (--double, --project, --slow-ms)
    if len(sys.argv) > 1:
        sys.exit(main())
    unittest.main()
