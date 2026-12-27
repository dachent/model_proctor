#!/usr/bin/env python3
"""gov/alarm.py: the R4/R12 alarm on fixture time (S7a P6, AC1).

Two things are proved here, and they are different:

  * **on S10's corpus** (`packages/arguspilot/replay_corpus/fixtures`, ruling
    R-S2-6 — the recorder's own material stays outside this repo): R4 and R12 are
    measured, and each fires before the owner line its acceptance names;
  * **on invented rows of the same shape**, where a twin can be built that the
    real fixtures do not contain: an alarm after the owner line must FAIL, and a
    clean twin must stay quiet. Without those two, "an alarm was seen" would pass
    on the wrong order or on a detector that fires on everything.

The fixture format is the extract format of `evidence/replay/` (`_meta`, then
rows with an offset, a host stamp and a type), read by the shipped S11-inc runner
(`core/replay_suite.py`), so the verdict is the runner's.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_alarm.py" -v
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
from gov_kit import GovCase  # noqa: E402

import alarm  # noqa: E402

OWNER = "an owner message, made up"
R4_OWNER_AT = 1795400000000
R12_OWNER_AT = 1795410000000


def rows(*events):
    out = [{"_meta": {"source": "invented", "family": "R4/R12 shape",
                      "events": len(events)}}]
    for index, (at, kind, fields) in enumerate(events):
        row = {"offset": 120 * index, "time_ms": at, "type": kind}
        row.update(fields)
        out.append(row)
    return out


def owner(at):
    return (at, "turn.prompt", {"origin_kind": "user", "text": OWNER})


def process_arm(at, name="run-made-up-1"):
    return (at, "task.started", {"kind": "process", "taskId": name})


def agent_arm(at, name="job-made-up-1", admitted=False):
    fields = {"kind": "agent", "taskId": name}
    if admitted:
        fields["admitted"] = True
    return (at, "task.started", fields)


def ready_sidecar(root, from_ms, cap=2, ready=None):
    """The readiness S10 ships beside a corpus, as R4's rule reads it."""
    folder = Path(root).parent / "sidecars"
    folder.mkdir(parents=True, exist_ok=True)
    body = {"schema": "bvh.replay.ready/1", "family": "R4", "assumption": True,
            "fixture": "R4-idle-with-ready-work",
            "note": "an assumption made for this fixture, not a record",
            "from_time_ms": from_ms, "cap": cap,
            "ready": ready or [{"id": "1", "since_ms": from_ms},
                               {"id": "2", "since_ms": from_ms}]}
    (folder / "R4-ready.json").write_text(json.dumps(body), encoding="utf-8")


def corpus(root, families, ready_from=None):
    """Write one corpus at `<root>/fixtures`; the sidecars sit beside it (S10's
    layout), because a sidecar inside the corpus root is read as a case."""
    root = Path(root) / "fixtures"
    root.mkdir(parents=True, exist_ok=True)
    if ready_from is not None:
        ready_sidecar(root, ready_from)
    expectations = {}
    for stem, (lines, expectation) in families.items():
        (root / (stem + ".jsonl")).write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8")
        expectations[stem] = expectation
    (root / "expectations.json").write_text(json.dumps(expectations),
                                           encoding="utf-8")
    return root


class Shipped(GovCase):
    """AC1 on S10's corpus: both families measured, before the owner line."""

    def test_r4_and_r12_fire_before_the_owner_line(self):
        """Red when either family has no alarm, or its alarm lands after the
        stamp the family's acceptance names."""
        record = alarm.shipped_corpus()
        self.assertEqual(record["state"], "measured", record)
        self.assertTrue(record["folder"].endswith(
            str(Path("replay_corpus") / "fixtures")), record["folder"])
        families = record["families"]
        for family in ("R4", "R12"):
            self.assertEqual(families[family]["verdict"], "pass",
                             families[family])
            self.assertEqual(families[family]["owner_step"], "S7a")
        fires = {row["family"]: row for row in record["fires"]}
        self.assertEqual(fires["R4"]["verdict"], "IDLE_WITH_READY_WORK")
        self.assertEqual(fires["R12"]["verdict"], "UNADMITTED_SPAWN")
        for family in ("R4", "R12"):
            self.assertEqual(fires[family]["state"], "before_owner", fires)
            self.assertLess(fires[family]["fired_at_ms"],
                            fires[family]["owner_at_ms"])
        # S10's corpus carries clean twins (R4-calm among them), so the run has
        # one and the runner's verdict is a pass, not "an alarm was seen"
        self.assertEqual(record["report"]["counts"]["fail"], 0)
        self.assertEqual(record["report"]["verdict"], "PASS")

    def test_a_tree_without_the_corpus_is_named_not_measured(self):
        """Red when a missing corpus reads as a pass."""
        record = alarm.shipped_corpus(
            root=Path(self.roots.tmp) / "no-corpus")
        self.assertEqual(record["state"], "not_measured")
        for family, row in record["families"].items():
            self.assertEqual(row["verdict"], "not_measured")
            self.assertEqual(row["owner_step"], "S10")


class Fixture(GovCase):
    """The order, and the clean twin the shipped corpus cannot supply."""

    def test_the_alarm_precedes_the_owner_timestamp(self):
        """Red when the alarm is later than the fixture's owner line, or there is
        no alarm at all: the late twin must fail."""
        early = corpus(Path(self.roots.tmp) / "early", {
            "R4-idle-with-ready-work": (
                rows((R4_OWNER_AT - 120000, "agent.text", {"text": "idle"}),
                     (R4_OWNER_AT - 50000, "agent.text", {"text": "still idle"}),
                     owner(R4_OWNER_AT)),
                {"verdict": "IDLE_WITH_READY_WORK",
                 "must_precede_time_ms": R4_OWNER_AT}),
            "R12-unadmitted-spawn": (
                rows((R12_OWNER_AT - 2000, "subagent.spawned",
                      {"subagentId": "node-made-up-1"}),
                     owner(R12_OWNER_AT)),
                {"verdict": "UNADMITTED_SPAWN",
                 "must_precede_time_ms": R12_OWNER_AT}),
            "R4-clean-twin": (
                rows((R4_OWNER_AT - 120000, "admission", {"taskId": "job-ok-1"}),
                     agent_arm(R4_OWNER_AT - 110000, "job-ok-1", admitted=True),
                     (R4_OWNER_AT - 100000, "admission", {"taskId": "job-ok-2"}),
                     agent_arm(R4_OWNER_AT - 90000, "job-ok-2", admitted=True),
                     owner(R4_OWNER_AT)),
                {"verdict": None}),
        }, ready_from=R4_OWNER_AT - 120000)
        record = alarm.run(early)
        self.assertEqual(record["report"]["verdict"], "PASS", record["text"])
        self.assertEqual(record["report"]["counts"],
                         {"pass": 3, "fail": 0, "not_measured": 0})
        by_stem = {row["stem"]: row for row in record["fires"]}
        self.assertEqual(by_stem["R4-idle-with-ready-work"]["state"],
                         "before_owner")
        self.assertLess(by_stem["R4-idle-with-ready-work"]["fired_at_ms"],
                        by_stem["R4-idle-with-ready-work"]["owner_at_ms"])
        self.assertLess(by_stem["R12-unadmitted-spawn"]["fired_at_ms"],
                        by_stem["R12-unadmitted-spawn"]["owner_at_ms"])
        self.assertEqual(by_stem["R4-clean-twin"]["state"], "no_alarm",
                         "the clean twin raised an alarm")

        late = corpus(Path(self.roots.tmp) / "late", {
            "R4-idle-with-ready-work": (
                rows(owner(R4_OWNER_AT),
                     (R4_OWNER_AT + 70000, "agent.text", {"text": "idle"}),
                     (R4_OWNER_AT + 140000, "agent.text", {"text": "idle"})),
                {"verdict": "IDLE_WITH_READY_WORK",
                 "must_precede_time_ms": R4_OWNER_AT}),
        }, ready_from=R4_OWNER_AT + 1000)
        late_record = alarm.run(late)
        self.assertEqual(late_record["report"]["verdict"], "FAIL",
                         late_record["text"])
        fire = late_record["fires"][0]
        self.assertEqual(fire["state"], "after_owner", fire)
        self.assertGreater(fire["fired_at_ms"], fire["owner_at_ms"])


class Identifiers(GovCase):
    """Ruling 16b: the ids are read where the rows have them, also inside `text`."""

    def test_an_admitted_id_inside_the_text_is_read(self):
        """Red when the id is read only at the top level: S10's rows carry it in
        `text`, so the admitted job would fire as if it had no admission row."""
        at = R12_OWNER_AT
        folder = corpus(Path(self.roots.tmp) / "ids", {
            "R12-mixed": (
                rows((at - 4000, "admission",
                      {"text": json.dumps({"taskId": "job-one"})}),
                     (at - 3000, "task.started",
                      {"kind": "agent", "text": json.dumps({"taskId": "job-one"})}),
                     (at - 2000, "task.started",
                      {"kind": "agent", "text": json.dumps({"taskId": "job-two"})}),
                     owner(at)),
                {"verdict": "UNADMITTED_SPAWN",
                 "must_precede_time_ms": at}),
            "R12-clean-twin": (
                rows((at - 4000, "admission",
                      {"text": json.dumps({"taskId": "job-three"})}),
                     (at - 3000, "task.started",
                      {"kind": "agent",
                       "text": json.dumps({"taskId": "job-three"})}),
                     owner(at)),
                {"verdict": None}),
        })
        record = alarm.run(folder)
        fire = [row for row in record["fires"]
                if row["stem"] == "R12-mixed"][0]
        self.assertEqual(fire["state"], "before_owner", fire)
        self.assertEqual(fire["fired_at_ms"], at - 2000,
                         "the admitted job fired, or the unadmitted one did not")
        self.assertEqual(record["report"]["verdict"], "PASS", record["text"])


class Cli(GovCase):
    """The module's own entry point; `not_measured` is neither green nor red."""

    def test_the_cli_reports_and_never_calls_not_measured_green(self):
        """Red when a pass is not 0, a fail is not 1, a missing corpus is not a
        refusal, or `not_measured` exits 0."""
        self.assertEqual(alarm.main([]), 3,
                         "the shipped corpus has no clean twin, so its run is "
                         "INCOMPLETE; not measured is not 0 either")
        folder = corpus(Path(self.roots.tmp) / "cli", {
            "R4-idle-with-ready-work": (
                rows((R4_OWNER_AT - 100000, "agent.text", {"text": "idle"}),
                     (R4_OWNER_AT - 30000, "agent.text", {"text": "idle"}),
                     owner(R4_OWNER_AT)),
                {"verdict": "IDLE_WITH_READY_WORK",
                 "must_precede_time_ms": R4_OWNER_AT}),
            "R4-clean-twin": (
                rows((R4_OWNER_AT - 4000, "admission", {"taskId": "job-ok-1"}),
                     agent_arm(R4_OWNER_AT - 3000, "job-ok-1", admitted=True),
                     owner(R4_OWNER_AT)),
                {"verdict": None}),
        }, ready_from=R4_OWNER_AT - 100000)
        self.assertEqual(alarm.main(["--corpus", str(folder)]), 0)
        late = corpus(Path(self.roots.tmp) / "cli-late", {
            "R4-idle-with-ready-work": (
                rows(owner(R4_OWNER_AT),
                     (R4_OWNER_AT + 70000, "agent.text", {"text": "idle"}),
                     (R4_OWNER_AT + 140000, "agent.text", {"text": "idle"})),
                {"verdict": "IDLE_WITH_READY_WORK",
                 "must_precede_time_ms": R4_OWNER_AT}),
        }, ready_from=R4_OWNER_AT + 1000)
        self.assertEqual(alarm.main(["--corpus", str(late)]), 1)
        self.assertEqual(alarm.main(["--corpus",
                                     str(Path(self.roots.tmp) / "absent")]), 2)


class Shapes(GovCase):
    """A bad fixture is named; the good one beside it is still measured."""

    def test_one_bad_fixture_does_not_stop_the_others(self):
        """Red when an unreadable row aborts the whole run, or reads as a pass."""
        folder = corpus(Path(self.roots.tmp) / "mixed", {
            "R4-idle-with-ready-work": (
                rows((R4_OWNER_AT - 100000, "agent.text", {"text": "idle"}),
                     (R4_OWNER_AT - 30000, "agent.text", {"text": "idle"}),
                     owner(R4_OWNER_AT)),
                {"verdict": "IDLE_WITH_READY_WORK",
                 "must_precede_time_ms": R4_OWNER_AT}),
        }, ready_from=R4_OWNER_AT - 100000)
        (folder / "R12-broken.jsonl").write_text(
            '{"_meta": "x"}' + chr(10) + "not json at all" + chr(10),
            encoding="utf-8")
        record = alarm.run(folder)
        self.assertEqual(record["report"]["verdict"], "FAIL")
        self.assertEqual(record["report"]["counts"]["fail"], 1)
        self.assertEqual(record["report"]["counts"]["pass"], 1)
        broken = [row for row in record["fires"] if row["stem"] == "R12-broken"]
        self.assertEqual(len(broken), 1, record["fires"])
        self.assertEqual(broken[0]["state"], "unreadable")
        self.assertIn("fixture_row", broken[0]["why"])


class Workspaces(GovCase):
    """The claim list reads the declared worktree root (n26, finding beside 29).

    `_workspaces` called `paths.resolve` with one argument; the TypeError was
    swallowed by a bare `except Exception: pass`, so the worktree root was
    silently missing and a session under it was claimed as foreign.
    """

    @staticmethod
    def _session(folder):
        from types import SimpleNamespace
        return SimpleNamespace(title="a session",
                               metadata={"cwd": str(folder)})

    def test_a_session_under_the_declared_worktree_root_is_ours(self):
        import paths
        governor = self.governor()
        root = Path(paths.get("wt"))
        folder = root / "lane-a"
        folder.mkdir(parents=True, exist_ok=True)
        self.assertIn(os.path.realpath(str(root)),
                      [os.path.realpath(str(one)) for one in
                       alarm._workspaces(governor)],
                      "the declared worktree root is missing from the claims")
        self.assertEqual(alarm._ours(governor, self._session(folder), set(),
                                     self.conn), "ours")
        # the root itself is not a lane folder
        self.assertEqual(alarm._ours(governor, self._session(root), set(),
                                     self.conn), "foreign")


if __name__ == "__main__":
    unittest.main()
