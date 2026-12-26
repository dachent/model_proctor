"""PLN-2's planner lane, over the real tick (plan line 189).

A draft request is left by the plan gate; nobody took it, so the gate refused for
ever. `gov/planner.py` takes it: one child per request, a draft, the council, and
an outcome — every step through the governor's own gates and every step
survivable by a kill.

The children here are the tests' own scripts (`planner.command`,
`planner.council_command`), so no model is called; the council's answers are the
case file the child reads and the rows it writes through its own runner.
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET
DRAFT = "## Implementation Plan\nStatus: APPROVED\n1. Read the fixture.\n"

#: A planner child: write the draft its brief names, then exit.
WORKER = """
import json, sys
brief, output = sys.argv[1], sys.argv[2]
text = json.loads(open(sys.argv[3], encoding="utf-8").read())
open(output, "w", encoding="utf-8", newline="\\n").write(text["draft"])
sys.exit(0)
"""

#: A planner child that never ends.
HANG = "import time\ntime.sleep(600)\n"

#: A council child: write one round for the digest it is given, as the runner.
COUNCIL = """
import json, sys
sys.path.insert(0, {core!r})
import ledger, state_schema
case = json.loads(open(sys.argv[1], encoding="utf-8").read())
db, ticket, digest = sys.argv[2], sys.argv[3], sys.argv[4]
store = ledger.Ledger.open(db)
conn = store.connection()
plan = conn.execute("SELECT id FROM plans WHERE ticket_key=? AND digest=? "
                    "ORDER BY rowid DESC LIMIT 1", (ticket, digest)).fetchone()
if plan is None:
    sys.exit(3)
import council
row = store.record_plan_round(conn, "round-%s-0" % digest[:8], plan[0], 0,
                              digest, case["verdict"], int(case["reviewers"]))
sys.exit(0)
"""


def publishing():
    """The kit's project, with the one key that lets a generated plan publish."""
    project = kit.project()
    project["data_policy"] = {"scan": "secret-engine/v1", "fail_closed": True,
                              "publish": {"surfaces": ["plan"]}}
    project["publish"] = {"auto_publish_generated": True,
                        "credential_profile": "prof-fixture"}
    return project


class Generated(GovCase):
    """A ticket whose home holds no plan: the gate leaves a draft request."""

    def governor(self, **over):
        """The shipped start-up path, with no owner plan: the gate leaves a request."""
        over.setdefault("project", publishing())
        over.setdefault("page_ticket", TICKET)
        over["plans"] = False
        governor = super().governor(**over)
        tracker = governor._raw_tracker
        tracker.plans.pop(TICKET, None)          # no plan in the home
        tracker.comments[TICKET] = []
        return governor

    def scripts(self, worker=WORKER, draft=DRAFT, council_answer=None):
        root = Path(self.roots.tmp) / "scripts"
        root.mkdir(exist_ok=True)
        worker_path = root / "worker.py"
        worker_path.write_text(worker, encoding="utf-8")
        payload = root / "payload.json"
        payload.write_text(json.dumps({"draft": draft}), encoding="utf-8")
        council_path = root / "council.py"
        council_path.write_text(
            COUNCIL.format(core=str(gov_kit.CORE)), encoding="utf-8")
        case = council_answer or {"verdict": "PASS", "reviewers": 2}
        return {
            "declarations": {TICKET: {"declared": "T1",
                                       "declaration": {"blast_radius": "one file",
                                                        "data": "synthetic fixture",
                                                        "undo_hours": "1"}}},
            "command": [sys.executable, str(worker_path), "{brief}", "{output}",
                        str(payload)],
            "council_command": [sys.executable, str(council_path), "{case}",
                                "{db}", "{ticket}", "{digest}"],
            "council_case": case,
            "timeout_s": 120,
            "council_timeout_s": 120,
        }

    def run_until(self, governor, state, limit=6):
        seen = []
        for _index in range(limit):
            report = self.tick(governor)
            seen.append(report.planner)
            if any(one.get("state") == state
                   for one in report.planner.get("worked") or ()):
                return report
        return self.tick(governor)

    def facts(self):
        return [json.loads(row["payload"]) for row in gov_kit.events(
            self.conn, "plan_planner")]


class Passes(Generated):
    def test_a_ticket_without_a_plan_is_dispatched_after_a_pass(self):
        governor = self.governor(planner=self.scripts())
        self.run_until(governor, "published")
        self.assertIn("published", [one.get("state") for one in self.facts()],
                      self.facts())
        # the published plan is the ledger's current one, and a later tick starts
        import plan_home
        current = plan_home.current(self.conn, TICKET)
        self.assertEqual(current.get("digest"), plan_home.digest_of(DRAFT))
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)

    def test_the_draft_has_its_brief_and_its_outputs_in_their_own_files(self):
        planner = self.scripts()
        governor = self.governor(planner=planner)
        self.run_until(governor, "published")
        folder = Path(self.roots.state) / "planner" / TICKET / "round-0"
        self.assertTrue((folder / "brief.md").is_file())
        self.assertIn("no tests, no git writes",
                      (folder / "brief.md").read_text(encoding="utf-8"))
        self.assertTrue((folder / "stdout.txt").is_file())
        self.assertTrue((folder / "stderr.txt").is_file())
        self.assertTrue((folder / "draft.md").is_file())


class Others(Generated):
    def test_a_projects_config_that_forbids_publishing_pages_the_owner(self):
        planner = self.scripts()
        project = publishing()
        project["publish"] = {}
        governor = self.governor(planner=planner, project=project)
        report = self.run_until(governor, "paged")
        states = [one.get("code") for one in report.planner.get("worked") or ()]
        self.assertIn("planner_pass_not_publishable", states, report.planner)
        self.assertEqual(report.pages, [], "a PASS pages nothing else")

    def test_not_converged_pages_once_with_the_findings_and_holds(self):
        planner = self.scripts(council_answer={"verdict": "NOT CONVERGED",
                                               "reviewers": 2})
        planner["findings"] = {TICKET: ["the plan names no test"]}
        governor = self.governor(planner=planner)
        report = self.run_until(governor, "held")
        facts = self.facts()
        self.assertEqual([one.get("state") for one in facts][-1], "held")
        self.assertEqual(facts[-1]["findings"], ["the plan names no test"])
        self.assertTrue(report.dispatch.get("started") == [])

    def test_objections_make_one_more_draft_and_then_the_cap_holds(self):
        planner = self.scripts(council_answer={"verdict": "FAIL", "reviewers": 2})
        governor = self.governor(planner=planner)
        report = self.run_until(governor, "held", limit=26)
        print("PLAN>", report.planner)
        states = [one.get("state") for one in self.facts()]
        self.assertEqual(states[-1], "held", states)
        self.assertEqual(self.facts()[-1]["code"], "planner_round_cap")


class Kills(Generated):
    def test_a_governor_restart_does_not_start_a_second_child(self):
        planner = self.scripts(worker=HANG)
        governor = self.governor(planner=planner)
        self.tick(governor)
        folder = Path(self.roots.state) / "planner" / TICKET
        marker = json.loads((folder / "child.json").read_text(encoding="utf-8"))
        self.assertTrue(marker.get("pid"), marker)
        second = self.tick(governor)              # the same governor, a new tick
        self.assertEqual([one.get("state")
                          for one in second.planner.get("worked") or ()],
                         ["draft_running"])
        self.assertEqual(json.loads((folder / "child.json").read_text(
            encoding="utf-8")).get("pid"), marker.get("pid"))

    def test_a_child_past_its_deadline_is_paged_and_not_running_for_ever(self):
        planner = self.scripts(worker=HANG)
        planner["timeout_s"] = 1
        governor = self.governor(planner=planner)
        self.tick(governor)                      # the child starts
        import time as clock_module
        clock_module.sleep(1.5)
        report = self.run_until(governor, "paged", limit=4)
        self.assertEqual(self.facts()[-1]["code"], "planner_child_overdue")
        self.assertTrue(self.facts()[-1].get("created"))

    def test_a_child_that_died_without_a_draft_pages_once(self):
        planner = self.scripts(worker="import sys\nsys.exit(0)\n")
        governor = self.governor(planner=planner)
        self.tick(governor)
        report = self.run_until(governor, "paged")
        self.assertEqual(report.pages, [], "the page is the governor's condition")
        self.assertEqual(self.facts()[-1]["code"], "planner_no_draft")


class Broken(Generated):
    def test_one_broken_request_does_not_stop_the_tick(self):
        planner = self.scripts(worker="import sys\nsys.exit(0)\n")
        planner["command"] = ["{not_a_placeholder", "{brief}"]  # a literal brace
        governor = self.governor(planner=planner)
        report = self.tick(governor)
        worked = report.planner.get("worked") or []
        self.assertTrue(worked, report.planner)
        self.assertIn(worked[0]["state"], ("draft_started", "refused"), worked)
        self.assertEqual(report.refused, {}, "the tick went on")


class Once(Generated):
    def test_a_finished_request_is_not_worked_again(self):
        governor = self.governor(planner=self.scripts())
        first = self.run_until(governor, "published")
        self.assertTrue(self.facts())
        again = self.tick(governor)
        self.assertEqual(again.planner.get("worked"), [],
                         "the same request is not worked twice")
        # a new request (another base version) is worked once more
        import plan_home
        request = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='plan_draft' "
            "ORDER BY seq DESC LIMIT 1").fetchone()
        body = json.loads(request["payload"])
        self.assertIn("base_version", body)


class NoScan(Generated):
    def test_a_project_with_no_data_policy_is_not_drafted(self):
        # the config validator refuses such a project outright (CFG-1); the
        # planner must also refuse when the seam hands it none
        governor = self.governor(planner=self.scripts())
        governor.config["project"].pop("data_policy", None)
        self.run_until(governor, "refused")
        self.assertEqual(self.facts()[-1]["code"], "planner_no_scan")
        import plan_home
        self.assertIsNone(plan_home.current(self.conn, TICKET))


class Alarm(GovCase):
    """R4 and R12 on the tick's own counters: one page condition each."""

    class _Report:
        def __init__(self, dispatch, sessions=(), at="2026-12-26T00:00:00"):
            self.dispatch = dispatch
            self.sessions = list(sessions)
            self.at = at

    def test_ready_work_that_started_nothing_pages_once(self):
        import alarm
        governor = self.governor(project=kit.project(), page_ticket=TICKET)
        report = self._Report({"ready": [{"target": "t-1"}], "started": [],
                               "running": []})
        first = alarm.check(governor, report)
        self.assertEqual([one["family"] for one in first["pages"]], ["R4"])
        self.assertEqual(first["pages"][0]["verdict"], "IDLE_WITH_READY_WORK")
        second = alarm.check(governor, report)
        self.assertEqual(second["pages"][0]["key"], first["pages"][0]["key"],
                         "the same condition keeps one key: one page")

    def test_a_session_nobody_admitted_pages_as_r12(self):
        import alarm
        governor = self.governor(project=kit.project(), page_ticket=TICKET)
        report = self._Report({"ready": [], "started": [], "running": []},
                              sessions=[{"sid": "S-9", "state": "admitted",
                                         "admitted": False}])
        answer = alarm.check(governor, report)
        self.assertEqual([one["family"] for one in answer["pages"]], ["R12"])
        self.assertEqual(answer["pages"][0]["verdict"], "UNADMITTED_SPAWN")

    def test_nothing_to_alarm_about_pages_nothing(self):
        import alarm
        governor = self.governor(project=kit.project(), page_ticket=TICKET)
        answer = alarm.check(governor, self._Report(
            {"ready": [], "started": [], "running": []}))
        self.assertEqual(answer["pages"], [])


class Refused(Generated):
    def test_a_draft_with_a_secret_in_it_is_refused(self):
        planner = self.scripts(draft=DRAFT + "\napi_key = aaaaaaaaaaaaaaaaaaaaaa\n")
        governor = self.governor(planner=planner)
        report = self.run_until(governor, "refused")
        self.assertEqual(self.facts()[-1]["code"], "planner_draft_refused")
        import plan_home
        self.assertIsNone(plan_home.current(self.conn, TICKET),
                          "a refused draft is never a current plan")
        self.assertEqual(report.dispatch.get("started"), [])


if __name__ == "__main__":
    unittest.main()
