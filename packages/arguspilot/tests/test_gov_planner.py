"""PLN-2's planner lane, over the real tick (plan line 189).

A draft request is left by the plan gate; nobody takes it, so the gate refuses
for ever. `gov/planner.py` takes it: one child per request, a draft, the
council, and an outcome — every step through the governor's own gates and every
step survivable by a kill.

The planner child is the test's own script (`planner.command`), so no model is
called. The council is the **shipped** `council.py run`, with its reviewers
reached through `gov.worker.launch` and `council_fake_worker.py` answering as
one blind reviewer: the rows are the runner's own, as in a live round.
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import test_wire_readiness as kit  # noqa: E402

TICKET = adapter_doubles.TICKET
COUNCIL_FILE = str(_PKG / "council.py")
FAKE_WORKER = str(_HERE / "council_fake_worker.py")
DRAFT = ("## Implementation Plan\n"
         "Status: DRAFT\n"
         "\n"
         "1. Read the fixture ticket.\n"
         "2. Write one file, then stop.\n"
         "3. Run the suite the project already has.\n")

#: A planner child: count its starts, then write the draft its brief names.
#: `first_dies` makes the first start leave nothing, as a child lost with the
#: governor that started it does.
WORKER = r"""
import json, os, sys
brief, output = sys.argv[1], sys.argv[2]
text = json.loads(open(sys.argv[3], encoding="utf-8").read())
counter = os.path.join(os.path.dirname(sys.argv[3]), "starts.txt")
seen = 0
if os.path.isfile(counter):
    seen = int(open(counter, encoding="utf-8").read() or 0)
open(counter, "w", encoding="utf-8", newline="\n").write(str(seen + 1))
if seen == 0 and text.get("first_dies"):
    sys.exit(0)
open(output, "w", encoding="utf-8", newline="\n").write(text["draft"])
sys.exit(0)
"""

#: A child that never ends.
HANG = "import time\ntime.sleep(600)\n"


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

    def scripts(self, worker=WORKER, draft=DRAFT, mode=None, first_dies=False):
        root = Path(self.roots.tmp) / "scripts"
        root.mkdir(exist_ok=True)
        worker_path = root / "worker.py"
        worker_path.write_text(worker, encoding="utf-8", newline="\n")
        payload = root / "payload.json"
        payload.write_text(json.dumps({"draft": draft,
                                       "first_dies": first_dies}),
                           encoding="utf-8")
        seats = {"r1": "m1", "r2": "m2", "chair": "m1"}
        workers = {}
        for seat, model in seats.items():
            run_dir = Path(self.roots.tmp) / "runs" / seat
            run_dir.mkdir(parents=True, exist_ok=True)
            body = {"model": model, "route": "worker"}
            body.update(mode or {})
            body.setdefault("mode", "pass")
            (run_dir / "mode.json").write_text(json.dumps(body),
                                              encoding="utf-8", newline="\n")
            workers[seat] = {"agent": "council-%s" % seat,
                             "workspace": str(root), "run_dir": str(run_dir),
                             "delegate": FAKE_WORKER}
        return {
            "declarations": {TICKET: {"declared": "T2",
                                      "declaration": {
                                          "blast_radius": "main",
                                          "data": "repo_code",
                                          "undo_hours": "<=2"}}},
            "command": [sys.executable, str(worker_path), "{brief}", "{output}",
                        str(payload)],
            "council_command": [
                sys.executable, COUNCIL_FILE, "run",
                "--draft", "{draft}", "--ticket", "{ticket}",
                "--plan-id", "{plan_id}", "--tier", "{tier}", "--db", "{db}",
                "--round", "{round}", "--work", "{work}", "--config", "{config}"],
            "reviewers": [
                {"id": "r1", "model": "m1", "route": "worker",
                 "chain": [{"model": "m1", "family": "google"}],
                 "worker": dict(workers["r1"])},
                {"id": "r2", "model": "m2", "route": "worker",
                 "chain": [{"model": "m2", "family": "openai"}],
                 "worker": dict(workers["r2"])}],
            "chair": {"id": "chair", "model": "m1", "route": "worker",
                      "chain": [{"model": "m1", "family": "google"}],
                      "worker": dict(workers["chair"])},
            "timeout_s": 120,
            "council_timeout_s": 180,
        }

    def run_until(self, governor, state, limit=8):
        """The tick whose work reached `state` (a page is read on that tick, not after)."""
        for _index in range(limit):
            report = self.tick(governor)
            if any(one.get("state") == state
                   for one in report.planner.get("worked") or ()):
                return report
        self.fail("no tick reached %r; last was %r; children said %r"
                  % (state, report.planner.get("worked"), self.evidence()))

    def evidence(self):
        """What the children wrote, always read before guessing why."""
        out = {}
        root = Path(self.roots.state) / "planner" / TICKET
        for path in sorted(root.glob("round-*")) + sorted(root.glob("council")):
            for name in ("stdout.txt", "stderr.txt"):
                one = path / name
                if one.is_file():
                    out[str(one)] = one.read_text(encoding="utf-8",
                                                  errors="replace")
        return out

    def facts(self):
        return [json.loads(row["payload"]) for row in gov_kit.events(
            self.conn, "plan_planner")]

    def starts(self):
        path = Path(self.roots.tmp) / "scripts" / "starts.txt"
        return int(path.read_text(encoding="utf-8")) if path.is_file() else 0


class Passes(Generated):
    def test_a_ticket_without_a_plan_is_dispatched_after_a_pass(self):
        governor = self.governor(planner=self.scripts())
        self.run_until(governor, "published")
        self.assertIn("published", [one.get("state") for one in self.facts()],
                      self.facts())
        # the published plan is the ledger's current one, under the plan path's
        # own text form, and a later tick starts the lane on it
        import jira_plan
        import plan_home
        current = plan_home.current(self.conn, TICKET)
        self.assertEqual(current.get("digest"),
                         plan_home.digest_of(jira_plan.document_text(DRAFT)))
        report = self.tick(governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         ["t-1"], report.dispatch)
        self.assertEqual(self.starts(), 1, "one planner child, not two")

    def test_the_draft_has_its_brief_and_its_outputs_in_their_own_files(self):
        governor = self.governor(planner=self.scripts())
        self.run_until(governor, "published")
        folder = Path(self.roots.state) / "planner" / TICKET / "round-0"
        self.assertTrue((folder / "brief.md").is_file())
        brief = (folder / "brief.md").read_text(encoding="utf-8")
        self.assertIn("no tests, no git writes", brief)
        # the ticket's own words arrive as data, fenced, from the tracker
        self.assertIn("```text", brief)
        self.assertIn("summary:", brief)
        self.assertTrue((folder / "stdout.txt").is_file())
        self.assertTrue((folder / "stderr.txt").is_file())
        self.assertTrue((folder / "draft.md").is_file())
        self.assertTrue((folder / "start.intent.json").is_file())
        # the council's work folder is one per ticket, with its own config
        council = Path(self.roots.state) / "planner" / TICKET / "council"
        self.assertTrue((council / "config.json").is_file())
        self.assertTrue((council / "round-1.record.json").is_file())
        config = json.loads((council / "config.json").read_text(encoding="utf-8"))
        self.assertTrue(config.get("policy"), "the project's data_policy")
        self.assertEqual(config["reviewers"][0]["route"], "worker")

    def test_an_unreadable_ticket_is_refused_not_drafted(self):
        import interfaces
        import planner

        class _Blind:
            def read_ticket(self, *_args, **_kwargs):
                raise interfaces.InterfaceRefused("Tracker", "read_ticket",
                                                  interfaces.ADAPTER_UNKNOWN,
                                                  "no answer")

        class _Governor:
            tracker = _Blind()

        with self.assertRaises(planner.PlannerRefused) as seen:
            planner.ticket_text(_Governor(), TICKET)
        self.assertEqual(seen.exception.code, interfaces.ADAPTER_UNKNOWN,
                         "the adapter's own code, not a guess")


class Others(Generated):
    def test_a_projects_config_that_forbids_publishing_pages_the_owner(self):
        project = publishing()
        project["publish"] = {}
        governor = self.governor(planner=self.scripts(), project=project)
        report = self.run_until(governor, "paged")
        codes = [one.get("code") for one in report.planner.get("worked") or ()]
        self.assertIn("planner_pass_not_publishable", codes, report.planner)
        self.assertEqual(report.pages, [], "a PASS pages nothing else")

    def test_not_converged_pages_once_with_the_findings_and_holds(self):
        planner = self.scripts(mode={"mode": "findings",
                                     "text": "the plan names no test"})
        governor = self.governor(planner=planner)
        self.run_until(governor, "held")
        facts = self.facts()
        self.assertEqual(facts[-1].get("state"), "held")
        self.assertEqual(facts[-1].get("code"), "planner_not_converged")
        self.assertTrue(any("the plan names no test" in one
                            for one in facts[-1].get("findings") or ()),
                        facts[-1])
        self.assertEqual(self.tick(governor).dispatch.get("started"), [])

    def test_a_round_that_is_not_clean_makes_one_more_draft_inside_the_cap(self):
        """The decision over the council's own record shape (an IN PROGRESS round).

        A T1 or T2 tier runs one council round, so a live round there is always
        at its cap (NOT CONVERGED); the more-draft path is the T3 tier's, whose
        round 1 is not its cap. The record is the shape `council.py run` writes.
        """
        import planner
        governor = self.governor(planner=self.scripts())
        target = planner._find(governor, TICKET)
        state = {"phase": "outcome", "rounds": 0, "tier": "T3", "digest": "d" * 64}
        record = {"verdict": "IN PROGRESS", "action": "CONTINUE",
                  "open_findings": [{"id": "F-1", "line": 2,
                                     "text": "the plan names no test"}]}
        answer = planner._from_record(governor, target, state, {}, None, record)
        self.assertEqual(answer["state"], "redraft", answer)
        marker = json.loads(planner.marker(governor.config,
                                           TICKET).read_text(encoding="utf-8"))
        self.assertEqual(marker["phase"], "draft")
        self.assertEqual(marker["objections"], ["the plan names no test"])
        # the same answer at the tier's last round is the cap: one page, held
        state = {"phase": "outcome", "rounds": 1, "tier": "T3",
                 "digest": "d" * 64}
        answer = planner._from_record(governor, target, state, {}, None, record)
        self.assertEqual(answer["state"], "held", answer)
        self.assertEqual(answer["code"], "planner_round_cap")
        self.assertEqual(answer["findings"], ["the plan names no test"])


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

    def test_a_child_lost_with_its_governor_is_started_again_once(self):
        import planner
        planner_config = self.scripts(first_dies=True)
        first = self.governor(planner=planner_config)
        self.tick(first)                          # attempt 1: leaves nothing
        folder = Path(self.roots.state) / "planner" / TICKET
        marker = json.loads((folder / "child.json").read_text(encoding="utf-8"))
        self.assertEqual(planner.alive(first, marker), False)
        first.close()                             # the governor that started it ends
        planner._reaped(first, marker)            # and its dead child is collected
        second = self.governor(planner=planner_config)   # a real second governor
        answer = self.tick(second)
        self.assertEqual([one.get("state") for one in answer.planner["worked"]],
                         ["lost_once_restarted"], answer.planner)
        self.run_until(second, "published")       # attempt 2 writes the draft
        self.assertEqual(self.starts(), 2, "started twice in all, never three")
        self.assertEqual([one.get("state") for one in self.facts()], ["published"])

    def test_a_child_past_its_deadline_is_paged_and_ended(self):
        planner = self.scripts(worker=HANG)
        planner["timeout_s"] = 1
        governor = self.governor(planner=planner)
        self.tick(governor)                      # the child starts
        import time as clock_module
        clock_module.sleep(1.5)
        report = self.run_until(governor, "paged", limit=4)
        self.assertEqual(self.facts()[-1]["code"], "planner_child_overdue")
        marker = json.loads((Path(self.roots.state) / "planner" / TICKET
                             / "child.json").read_text(encoding="utf-8"))
        self.assertEqual(marker.get("phase"), "done")
        self.assertIsNone(marker.get("pid"))
        self.assertEqual(report.planner["worked"][0]["state"], "paged")

    def test_a_council_past_its_deadline_is_paged_and_ended(self):
        planner = self.scripts()
        planner["council_command"] = [sys.executable, "-c", HANG]
        planner["council_timeout_s"] = 1
        governor = self.governor(planner=planner)
        self.tick(governor)                      # draft started
        self.run_until(governor, "drafted")
        self.tick(governor)                      # the council starts
        import time as clock_module
        clock_module.sleep(1.5)
        self.run_until(governor, "paged", limit=4)
        self.assertEqual(self.facts()[-1]["code"], "planner_council_overdue")

    def test_a_council_that_writes_no_record_pages_once(self):
        planner = self.scripts()
        planner["council_command"] = [sys.executable, "-c", "pass"]
        governor = self.governor(planner=planner)
        self.tick(governor)
        self.run_until(governor, "drafted")
        first = self.tick(governor)              # attempt 1: no record
        first = self.tick(governor)              # the record is missing: restart once
        self.assertIn(first.planner["worked"][0]["state"],
                      ("council_done", "council_lost_once_restarted",
                       "paged"), first.planner)
        self.run_until(governor, "paged", limit=6)
        self.assertEqual(self.facts()[-1]["code"], "planner_council_missing")


class Once(Generated):
    def test_a_finished_request_is_not_worked_again(self):
        governor = self.governor(planner=self.scripts())
        self.run_until(governor, "published")
        self.assertTrue(self.facts())
        again = self.tick(governor)
        self.assertEqual(again.planner.get("worked"), [],
                         "the same request is not worked twice")
        # the planner's own "drafted" event is not read as the newest request
        import planner
        seen = planner.requests(self.conn)
        self.assertEqual(list(seen), [TICKET])
        body = seen[TICKET]["payload"]
        self.assertIn("base_version", body)


class Broken(Generated):
    def test_one_broken_request_does_not_stop_the_tick(self):
        planner = self.scripts()
        planner["command"] = ["{not_a_placeholder", "{brief}"]  # a literal brace
        governor = self.governor(planner=planner)
        report = self.tick(governor)
        worked = report.planner.get("worked") or []
        self.assertTrue(worked, report.planner)
        self.assertIn(worked[0]["state"], ("draft_started", "refused"), worked)
        self.assertEqual(report.refused, {}, "the tick went on")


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


class Refused(Generated):
    def test_a_draft_with_a_secret_in_it_is_refused(self):
        planner = self.scripts(draft=DRAFT + "\napi_key = aaaaaaaaaaaaaaaaaaaaaa\n")
        governor = self.governor(planner=planner)
        report = self.run_until(governor, "refused")
        self.assertEqual(self.facts()[-1]["code"], "planner_draft_refused")
        import plan_home
        self.assertIsNone(plan_home.current(self.conn, TICKET),
                          "a refused draft is never a current plan")
        self.assertEqual(report.planner["worked"][0]["state"], "refused")


class Room(Generated):
    def test_a_cap_with_no_room_starts_nothing(self):
        import planner
        config = self.scripts()
        governor = self.governor(planner=config)
        target = planner._find(governor, TICKET)
        state = {"phase": "draft", "rounds": 0, "tier": "T1", "base_version": ""}
        answer = planner._draft(governor, target, {"base_version": ""},
                                config["command"], 120.0, config, state,
                                None, 0)
        self.assertEqual(answer["state"], "no_room", answer)
        self.assertEqual(self.starts(), 0, "a full cap starts no child")

        class _Open:
            cap = {"state": "running"}

        self.assertIsNone(planner._room(_Open(), governor),
                          "a cap that names no capacity blocks nothing")


if __name__ == "__main__":
    unittest.main()
