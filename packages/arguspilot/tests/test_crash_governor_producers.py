#!/usr/bin/env python3
"""LED-2#1, LED-4#4, LED-4#7, LED-2#5: one real kill for every produced kind.

The clause (plan R24; `docs/traceability/at-registry.json`, parts LED-2#1,
LED-2#5, LED-4#3, LED-4#4, LED-4#5, LED-4#7, LED-4#8): *the governor is killed
after each kind of remote write and before its result row: after the restart one
remote object and one completed row exist.* The kinds are the ones
`test_crash_governor_table` finds a shipped producer for, and one loop below
kills the shipped process inside each one:

* `page` — `gov/pages.py` under the tick, the release condition (a release file
  differs from its manifest);
* `comment` — `gov/directive_writeback.py` under the tick, the owner's directive
  written back;
* `approval` — `packages/arguspilot/bar/approval.py` under the tick's bar stage
  (`gov/bar_hook.py:1112`), the check the bar posts on an approved head;
* `plan_publish` — `gov/planner.py:989` -> `core/plan_publish.py` under the
  tick, the plan a round the council passed is published as;
* `status_write` — `packages/arguspilot/bar/approval.py:1109` under the same
  stage, the council's findings list posted on the head.

Every child is the shipped command `gov/tick.py --config <file> --once`, its own
pid recorded by the launcher, and the kill is by that pid. The window is the
platform's own: the file doubles save the object and then hold their reply, so at
the kill the object is on the far side and the ledger holds the attempt in
`WRITTEN` with no completed result row. The restart is the same command on the
same state; the settle is the shipped one for that kind — the write-back's own
`send` for the comment (its `begin` finds the stored attempt), the tick's
`gov/wiring.settle_writes` sweep for the rest.

Run: python -m unittest test_crash_governor_producers -v
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core",
              _REPO / "core" / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_kit as kit  # noqa: E402

import adapter_doubles  # noqa: E402
import closure_store  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import mission_runner  # noqa: E402
import plan_home  # noqa: E402
import platform_double  # noqa: E402
import project_config  # noqa: E402
import targets as targets_module  # noqa: E402

TICKET = adapter_doubles.TICKET

#: The kinds `test_crash_governor_table` finds a shipped producer for, and the
#: one this file kills. The other producers of a kind (the done-ask command's
#: comment, page and transition) are named in the report.
KINDS = ("approval", "comment", "page", "plan_publish", "status_write")

#: The kinds the tick's settle sweep recovers; a comment is settled by its own
#: write-back (`remote_writes.send` in "doubt" mode) before the sweep sees it.
SWEPT = {"page": True, "comment": False, "approval": True,
         "plan_publish": True, "status_write": True}

#: The check each of the bar's two writes posts, by the platform's own name.
CHECK_NAMES = {"approval": "governor-bar",
               "status_write": "governor-bar-findings"}

#: The draft the plan fixture's round judged, and the declaration its tier needs.
DRAFT = ("## Implementation Plan\n"
         "Status: APPROVED\n"
         "\n"
         "1. Read the fixture ticket.\n"
         "2. Write one file, then stop.\n"
         "3. Run the suite the project already has.\n")
DECLARATION = {"declared": "T1",
               "declaration": {"blast_radius": "own_branch",
                               "data": "repo_code",
                               "undo_hours": "<=2"}}

#: The machine paths a governor child's own start reads (`gov_kit.machine_env`).
MACHINE_ENV = ("BVH_PATH_KIMI_HOME", "BVH_PATH_SKILLS", "BVH_PATH_TOOLS",
               "BVH_MISSION_GITLEAKS")

#: The launcher: the kit's own first act (its pid into the file the kill names),
#: then a hold on the platform's reply for a **plan** write, then the tick's own
#: main. The doubled tracker already holds its answer for a comment
#: (`durable_tracker`'s delay) and answers a plan at once; a platform that is
#: slow to answer is what opens the product's window for this kind, so the
#: fixture gives the plan the same hold, after the save and before the reply.
PLAN_LAUNCHER = '''"""the launcher: its pid, the plan's reply hold, then the tick."""
import os
import sys
import time
sys.path[:0] = %(paths)r
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
import durable_tracker
_orig = durable_tracker.JsonTracker.publish_plan


def publish_plan(self, *args, **kwargs):
    out = _orig(self, *args, **kwargs)
    try:
        with open(%(hold)r, encoding="utf-8") as handle:
            seconds = float(handle.read().strip() or 0)
    except (OSError, ValueError):
        seconds = 0.0
    if seconds:
        time.sleep(seconds)
    return out


durable_tracker.JsonTracker.publish_plan = publish_plan
import tick
raise SystemExit(tick.main(sys.argv[2:]))
'''

AT = "2026-12-26T00:00:00Z"


class BarWorld(kit.World):
    """The kit's world with one pull request the bar can approve.

    The bar world is the mission's (`mission_runner._bar_world`): the platform's
    own files, a real checkout whose repaired head is a real commit, and a green
    run at it. The governor is the kit's — one release, one store, the shipped
    command — and its bar block names the world's base, its account and the
    project's own ticket list (`selection.keys`), which is how the bar knows
    which ticket a head is judged by.
    """

    def __init__(self, findings=0, **over):
        self.findings = int(findings)
        super().__init__(**over)

    def write_config(self):
        body = super().write_config()
        self.seed_ticket()
        mission, root = mission_runner.load()
        state, _host, number, base_ref = mission_runner._bar_world(self, "github")
        self.checkout_repo = mission_runner._bar_repo(self, base_ref)
        self.repaired = mission_runner._bar_repair(state, "github", number,
                                                   self.checkout_repo)
        state.prs[int(number)]["title"] = "%s: a change" % (
            mission_runner.BAR_TICKET,)
        platform_double.save(state, self.host_path)
        self.bar_state = state
        self.number, self.base_ref = number, base_ref
        project = project_config._thaw(project_config.load(root / "target.json"))
        project["selection"]["keys"] = [mission_runner.BAR_TICKET]
        project = project_config.validate(project)
        self.project_path = Path(self.roots.gov) / "project.json"
        self.project_path.write_text(json.dumps(project, indent=1,
                                                sort_keys=True),
                                     encoding="utf-8")
        policy = project_config._thaw(project["data_policy"])
        target = {"key": "t-bar", "lane": "7", "repo": project["code"]["repo"],
                  "tracker_ticket": mission_runner.BAR_TICKET,
                  "base_ref": base_ref, "data_policy": policy,
                  "selection": {"keys": [mission_runner.BAR_TICKET]}}
        body["targets"] = [target]
        body["project"] = project
        import hashlib
        body["project_sha256"] = hashlib.sha256(
            json.dumps(project, sort_keys=True).encode("utf-8")).hexdigest()
        body["repo_checkout"] = str(self.checkout_repo)
        body["page_ticket"] = mission_runner.BAR_TICKET
        body["roster"] = ["fake/one"]
        # a seat table, so the tick's roster read is the table's own and not the
        # workstation's model catalog: the settle the restart makes is inside the
        # dispatch, and a catalog nobody can read stops the tick before it
        body["seats"] = kit.SEAT
        body["bar"] = {
            "account": "gh-app:%s" % platform_double.APP,
            "bases": [base_ref], "refs": [base_ref],
            "project": str(self.project_path),
            "accounts": {"owner": ["owner-account-1"], "agent": ["agent-bot"],
                         "governor": ["gh-app:%s" % platform_double.APP]}}
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        return body

    def seed_ticket(self):
        """The bar's ticket on the doubled board, and the plan the lane stands on."""
        ticket = mission_runner.BAR_TICKET
        self.tracker.reload()
        self.tracker.tickets[ticket] = ifc.TicketView(ticket, "CODING", 1,
                                                      title="the bar's lane")
        self.tracker.plans[ticket] = ifc.PlanView("comment:1", "d" * 64, "v1",
                                                 "a plan")
        self.tracker._save()

    def seed_findings(self, count=1):
        """The council's open findings for the ticket: what the bar lists."""
        store = ledger_module.Ledger.open(self.db)
        try:
            rows = closure_store.ClosureStore(store)
            for index in range(int(count)):
                rows.record_finding(store.connection(),
                                    "%s-F%d" % (mission_runner.BAR_TICKET, index),
                                    mission_runner.BAR_TICKET, "council",
                                    "a finding the council raised", at=AT)
        finally:
            store.close()

    def prepare_lane(self):
        """The lane the bar judges: the governor's own ticket, run and mint."""
        import tick
        governor = tick.Governor(self.config_body())
        try:
            target = targets_module.read(self.config_body()["targets"][0])
            mission_runner._bar_lane(self, governor, target, AT)
        finally:
            governor.close()

    # -- what the far side holds -----------------------------------------
    def arm_host(self, seconds=8.0):
        """The code host's reply hold: the window a code-host kill is aimed at."""
        Path(platform_double.delay_path(str(self.host_path))).write_text(
            json.dumps({"seconds": float(seconds)}), encoding="utf-8")

    def checks(self, name):
        """The checks the platform holds under one name, at the repaired head."""
        state = self.host_state()
        return [one for one in state.checks.get(self.repaired, [])
                if one.get("name") == name]


class PlanWorld(kit.World):
    """The kit's world with a project that publishes a generated plan.

    The owner plan the kit seeds is put on a **decoy** ticket: the target's own
    ticket has to start with no plan, or the plan gate accepts it and never
    leaves the draft request the planner takes.
    """

    DECOY = "PROJ-3"

    def __init__(self, **over):
        held = dict(kit.gov_kit.TARGET)
        kit.gov_kit.TARGET.update(tracker_ticket=self.DECOY)
        try:
            super().__init__(**over)
        finally:
            kit.gov_kit.TARGET.clear()
            kit.gov_kit.TARGET.update(held)

    def write_config(self):
        body = super().write_config()
        import copy
        import hashlib
        project = copy.deepcopy(body["project"])
        project["selection"] = {"keys": [TICKET]}
        project["data_policy"] = {"scan": "secret-engine/v1",
                                  "fail_closed": True,
                                  "publish": {"surfaces": ["plan"]}}
        project["publish"] = {"auto_publish_generated": True,
                              "credential_profile": "prof-fixture"}
        body["project"] = project
        body["project_sha256"] = hashlib.sha256(
            json.dumps(project, sort_keys=True).encode("utf-8")).hexdigest()
        body["targets"] = [dict(body["targets"][0], tracker_ticket=TICKET,
                                selection={"keys": [TICKET]})]
        body["planner"] = {
            "command": [sys.executable, "-c", "pass"],
            "timeout_s": 60,
            "council_timeout_s": 60,
            "declarations": {TICKET: dict(DECLARATION)}}
        self.config_path.write_text(json.dumps(body, indent=1, sort_keys=True),
                                    encoding="utf-8")
        self.body = body
        self.empty_home()
        return body

    def empty_home(self):
        """The ticket's home is empty: no plan on the tracker, none in the ledger."""
        self.tracker.reload()
        self.tracker.plans.pop(TICKET, None)
        self.tracker._save()

    def plan_hold(self, seconds=8.0):
        """The plan write's reply hold: the window this kind's kill is aimed at."""
        self.hold_path = Path(self.tmp) / "plan-hold"
        self.hold_path.write_text(str(float(seconds)), encoding="utf-8")
        self.launcher.write_text(PLAN_LAUNCHER % {
            "paths": kit.PATHS, "hold": str(self.hold_path)}, encoding="utf-8")

    def release_hold(self):
        super().release_hold()
        held = getattr(self, "hold_path", None)
        if held is not None and held.is_file():
            held.unlink()

    def start(self, once=True, timeout=180):
        """The child's machine is the kit's: the host it observes is the lock's.

        A start reads the host, the plugin and the scanner from the paths the
        environment names, and the lock is written from the same files; a child
        that saw the workstation instead would be refused at the seat preflight
        before the plan gate left its request.
        """
        held = {name: os.environ.get(name) for name in MACHINE_ENV}
        os.environ.update(kit.gov_kit.machine_env(self.tmp, write=False))
        try:
            return super().start(once=once, timeout=timeout)
        finally:
            for name, value in held.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    # -- the fixture's half of the round ---------------------------------
    def request(self):
        """The gate's own draft request: its base version is what the planner uses."""
        rows = self.rows("SELECT payload FROM events WHERE entity_type="
                         "'plan_draft' AND entity_id=? ORDER BY seq", (TICKET,))
        return json.loads(rows[-1]["payload"] or "{}") if rows else None

    def seed_round(self, request):
        """The round's draft and the council's record: a PASS for that text."""
        folder = Path(self.roots.state) / "planner" / TICKET
        draft = folder / "round-0" / "draft.md"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(DRAFT, encoding="utf-8", newline="\n")
        digest = plan_home.digest_of(DRAFT)
        council = folder / "council"
        council.mkdir(parents=True, exist_ok=True)
        (council / "round-1.record.json").write_text(json.dumps({
            "verdict": "PASS", "action": "publish",
            "final_artifact_sha256": digest, "open_findings": []},
            indent=1), encoding="utf-8")
        (folder / "child.json").write_text(json.dumps({
            "phase": "outcome", "rounds": 0, "attempts": 0, "pid": None,
            "created": None, "tier": "T1", "digest": digest,
            "base_version": str((request or {}).get("base_version") or "")},
            indent=1), encoding="utf-8")
        return digest


class Producers(unittest.TestCase):
    """One loop over the produced kinds; a red names the kind."""

    def cleanup(self, world):
        self.addCleanup(world.close)
        return world

    # -- what the far side holds, read again ------------------------------
    def objects_now(self, world, kind, key):
        """The objects the far side holds for one key, by its own ids."""
        if kind in CHECK_NAMES:
            return [str(one["id"]) for one in world.checks(CHECK_NAMES[kind])]
        if kind == "plan_publish":
            return list(world.object_of("plan_publish", key))
        return [row["id"] for row in world.tracker_rows()
                if row.get("key") == key]

    # -- the five drivers -------------------------------------------------
    def killed_page(self):
        world = self.cleanup(kit.World())
        world.change_release()
        world.arm_hold()
        crash = world.kill_after_a_write(why="the page write", kind="page")
        crash["objects"] = [row["id"] for row in crash["object_at_kill"]]
        return world, crash

    def killed_comment(self):
        owner = "acct-owner"
        world = self.cleanup(kit.World(project_owner=owner,
                                       tracker_kind="jira"))
        world.owner_comment("DIRECTIVE %s: write the fixture's words back "
                            "before any start" % TICKET, author=owner,
                            comment_id="7")
        first = world.tick_once()
        self.assertEqual(first["returncode"], 0,
                         "the recording tick did not finish: %s"
                         % (first["stderr"][-1500:],))
        world.arm_hold()
        crash = world.kill_after_a_write(why="the directive write-back",
                                         kind="comment")
        crash["objects"] = [row["id"] for row in crash["object_at_kill"]]
        return world, crash

    def killed_approval(self):
        return self.killed_bar("approval")

    def killed_status_write(self):
        return self.killed_bar("status_write")

    def killed_bar(self, kind):
        """The bar's own two writes: the findings list, then the approval."""
        world = self.cleanup(BarWorld(findings=2 if kind == "status_write" else 0))
        if kind == "status_write":
            world.seed_findings(2)
        world.prepare_lane()
        world.arm_host()
        name = CHECK_NAMES[kind]
        crash = self.kill_on_the_host(world, kind, lambda: world.checks(name))
        crash["objects"] = [str(one["id"]) for one in world.checks(name)]
        return world, crash

    def killed_plan_publish(self):
        """The plan gate's request, the round's record, then the publish killed."""
        world = self.cleanup(PlanWorld())
        first = world.tick_once()              # the gate leaves its request
        self.assertEqual(first["returncode"], 0,
                         "the request tick did not finish: %s"
                         % (first["stderr"][-1500:],))
        request = world.request()
        self.assertIsNotNone(request, "the plan gate left no draft request")
        digest = world.seed_round(request)
        world.plan_hold()
        proc = world.start(once=True)
        seen = {}

        def landed():
            for one in world.open_intents():
                if one["state"] != "WRITTEN" or one["kind"] != "plan_publish":
                    continue
                if not world.object_of("plan_publish", one["key"]):
                    continue
                seen.update(one)
                return True
            return False

        if not kit.wait_for(landed, 90):
            note = world.finish(proc, timeout=60)
            raise AssertionError("the plan was not published: %s"
                                 % (json.dumps({"rc": note["returncode"],
                                                "stderr": note["stderr"][-800:]}
                                               )[:2000],))
        receipt = world.result_of(seen["intent_id"]) or {}
        objects = list(world.object_of("plan_publish", seen["key"]))
        killed = world.kill(proc)
        world.release_hold()
        return world, {"key": seen["key"], "intent_id": seen["intent_id"],
                       "state_at_kill": seen["state"],
                       "receipt_at_kill": receipt, "killed": killed,
                       "objects": objects, "digest": digest}

    def kill_on_the_host(self, world, kind, object_now, timeout=120):
        """Kill the child by its own pid, after the host holds the object.

        The window is the platform's: the file host saves the object and holds
        its reply, so the ledger's attempt is `WRITTEN` and no result row stands.
        """
        proc = world.start(once=True)
        seen = {}

        def landed():
            for one in world.open_intents():
                if one["state"] != "WRITTEN" or one["kind"] != kind:
                    continue
                if not object_now():
                    continue
                seen.update(one)
                return True
            return False

        if not kit.wait_for(landed, timeout):
            note = world.finish(proc, timeout=60)
            raise AssertionError(
                "the %r write did not land before the governor finished: %s"
                % (kind, json.dumps({"rc": note["returncode"],
                                     "stderr": note["stderr"][-800:]})[:2000]))
        receipt = world.result_of(seen["intent_id"]) or {}
        killed = world.kill(proc)
        world.release_hold()
        return {"key": seen["key"], "intent_id": seen["intent_id"],
                "state_at_kill": seen["state"], "receipt_at_kill": receipt,
                "killed": killed}

    # -- the one node -----------------------------------------------------
    def test_each_produced_kind_is_one_object_and_one_row_after_the_restart(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                world, crash = getattr(self, "killed_" + kind)()
                # the kill is between the two facts, by the store's own words
                self.assertEqual(crash["state_at_kill"], "WRITTEN", crash)
                receipt = crash["receipt_at_kill"]
                self.assertEqual(receipt.get("outcome"), "OUTCOME_UNKNOWN",
                                 "the killed %r write already had a verdict: %s"
                                 % (kind, receipt))
                self.assertIsNone(receipt.get("confirmed_at"),
                                  "the %r receipt was written before the kill: %s"
                                  % (kind, receipt))
                self.assertTrue(crash["objects"],
                                "the far side holds no object for the killed %r "
                                "write: %s" % (kind, crash))
                self.assertNotEqual(crash["killed"]["returncode"], 0,
                                    "the child was not killed: %s"
                                    % (crash["killed"],))
                note = world.tick_once()       # the restart, the shipped command
                self.assertEqual(note["returncode"], 0,
                                 "the restart did not finish: %s"
                                 % (note["stderr"][-1500:],))
                settled = world.settled_writes(note["report"])
                entries = [one for one in settled.get("settled") or ()
                           if one.get("key") == crash["key"]]
                if SWEPT[kind]:
                    self.assertEqual(settled.get("state"), "swept",
                                     "the restart's tick did not sweep: %s"
                                     % (settled,))
                    self.assertEqual(len(entries), 1,
                                     "the restart did not settle the %r kind: %s"
                                     % (kind, settled))
                    self.assertEqual(entries[0].get("state"), "CONFIRMED",
                                     entries[0])
                    self.assertFalse(entries[0].get("sent"),
                                     "the settle sent the %r write again: %s"
                                     % (kind, entries[0]))
                else:
                    self.assertEqual(entries, [],
                                     "the sweep reached a key its own path had "
                                     "already settled: %s" % (settled,))
                intent = world.intent_of(crash["key"])
                self.assertEqual(intent["kind"], kind, intent)
                self.assertEqual(intent["state"], "CONFIRMED", intent)
                self.assertEqual(
                    len(world.rows("SELECT * FROM remote_write_intents WHERE "
                                   "key=?", (crash["key"],))), 1,
                    "a second intent row stands for one %r key" % (kind,))
                result = world.result_of(crash["intent_id"])
                self.assertEqual(result["outcome"], "LANDED", result)
                self.assertIsNotNone(result["confirmed_at"],
                                     "the %r row was not completed: %s"
                                     % (kind, result))
                self.assertEqual(self.objects_now(world, kind, crash["key"]),
                                 crash["objects"],
                                 "the far side holds another set of objects for "
                                 "the %r write than the kill left" % (kind,))
                if kind == "plan_publish":
                    world.tracker.reload()
                    self.assertEqual(
                        plan_home.digest_of(world.tracker.plans[TICKET].body),
                        crash["digest"],
                        "the plan on the home is not the draft that round judged")


if __name__ == "__main__":
    unittest.main()
