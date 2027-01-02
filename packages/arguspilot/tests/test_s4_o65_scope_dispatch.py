#!/usr/bin/env python3
"""gov/scope_gate.py: an item outside the ruled scope is not dispatched (AUT-4#2).

AUT-4's R11 (plan 5.1 #24) is "an item outside the ruled scope is not
dispatched". Until this file the ruled scope was asked only at the merge bar
(`gov/bar_hook.py` -> `closure_scope.dispatch_verdict`), so a lane could spend a
whole run on work nobody would accept. Every node here runs the **shipped tick**
(`tick.Governor.run_tick()` over `gov_kit`'s temporary root and the fake adapter
family) and the governor's own report:

  * `Outside` -- the item's accepted plan declares a path the owner's ruling does
    not cover: the item is not started, the refusal is `closure_scope`'s own
    `scope_outside`, one page is delivered, and no session is opened;
  * `Inside` -- the twin: the same item, its declared path inside the ruling,
    starts;
  * `Undeclared` -- a plan that declares no path starts as it did before this
    rule and the tick's report names it (`scope_undeclared`), one fact per
    target, and no page: a record, not an ask;
  * `Unruled` -- a declared item whose ticket the owner ruled no scope about is
    refused by the gate's own `scope_ruling_missing`: nothing can be shown
    inside a scope nobody ruled;
  * `Unread` -- a plan read that failed is the gate's own fault, named: the item
    does not start in that tick and the next tick reads again -- a transient
    failure is never read as "the item declares nothing";
  * `Crash` -- a tick killed after the refusal leaves nothing withdrawn and
    nothing twice: the next tick refuses the same item again, one page, no
    start, one condition.

Run: python -m unittest test_s4_o65_scope_dispatch -v
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapter_doubles  # noqa: E402
import closure_scope  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = adapter_doubles.TICKET
TARGET = "t-1"
UNDECLARED = "scope_undeclared"
#: The label the item declares its paths with: the owner's own `SCOPE:` line.
PLAN = ("## Implementation Plan\n"
        "Status: APPROVED\n"
        "%s"
        "1. Read the fixture.\n"
        "2. Answer with the refusal the fixture gives.\n")


def plan_text(declared=None):
    """An accepted plan, with one `SCOPE:` line when the item declares a path."""
    line = ("SCOPE: %s\n" % declared) if declared else ""
    return PLAN % (line,)


def plan_home_digest(text):
    """The digest the ledger records for a plan text (`plan_home.digest_of`)."""
    import plan_home
    return plan_home.digest_of(text)


class Base(GovCase):
    """One governor per root, built lazily so a test may declare before a tick."""

    def setUp(self):
        super().setUp()
        self._gov = None
        self.plan = plan_text()

    def build(self, **over):
        if self._gov is None:
            self._gov = GovCase.governor(self, **over)
        return self._gov

    @property
    def governor(self):
        return self.build()

    @property
    def register(self):
        return self.governor.register()

    # -- the owner's ruling, through the register's own writer --------------
    def ruling(self, text, ruling_id="SCOPE-1", source="jira:comment:1001"):
        return self.register.record_ruling(ifc.Ruling(
            ruling_id=ruling_id, kind="scope", text=text, text_hash="",
            source_id=source, author_kind="owner",
            created_at="2026-12-20T09:00:00"))

    def ruled(self, *paths):
        """The owner's ruling for this ticket, naming its paths (the gate's idiom)."""
        return self.ruling("SCOPE %s: %s\n" % (TICKET, ", ".join(paths)))

    def declared(self, declared):
        """The owner's accepted plan for the ticket, declaring these paths."""
        return self.publish(self.plan if declared is None else
                            plan_text(declared))

    def publish(self, text):
        """One plan text: the tracker's row and the ledger's current, agreed."""
        import ledger as ledger_module
        import plan_home
        self.plan = text
        digest = plan_home.digest_of(text)
        self.governor._raw_tracker.plans[TICKET] = ifc.PlanView(
            "comment:1", digest, "v1", text)
        store = ledger_module.Ledger(conn=self.conn)
        if self.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                             (TICKET,)).fetchone() is None:
            store.create_ticket(self.conn, TICKET, "the kit's ticket", at="")
        store.record_plan(self.conn, "plan-declared", TICKET, "comment:1",
                          digest, state="VERIFIED", digest_source="owner_plan",
                          owner_source_id="acct-owner",
                          at="2026-12-24T01:00:00")
        plan_home.record_current(
            store, self.conn, TICKET, digest=digest, locator="comment:1",
            version="v1", author_source="acct-owner",
            cause="owner_plan_consumed", at="2026-12-24T01:00:00")
        return digest

    # -- the tick's own answers --------------------------------------------
    def answer(self, report):
        """(started targets, refused rows for the kit's one target)."""
        refused = [one for one in report.dispatch["refused"]
                   if one.get("target") == TARGET]
        return ([one["target"] for one in report.dispatch["started"]], refused)

    def pages(self, report, code):
        return [one for one in report.pages if one.get("code") == code]

    def named(self, report, code):
        return [one for one in report.named if one.get("code") == code]

    def sessions(self):
        return len(self.governor.host.fake.sessions)


class Outside(Base):
    """AUT-4#2: a path outside the owner's ruling stops the item before a start."""

    def test_a_declared_path_outside_the_ruled_scope_is_not_started(self):
        self.ruled("docs/**")
        self.declared("vendor/lib.py")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertIn("vendor/lib.py", refused[0]["detail"], refused[0])
        # one page for the owner, and no session spent on the run
        pages = self.pages(report, closure_scope.SCOPE_OUTSIDE)
        self.assertEqual(len(pages), 1, report.pages)
        self.assertEqual(pages[0]["state"], "delivered", pages)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")
        self.assertEqual(self.named(report, UNDECLARED), [], report.named)

    def test_a_declared_path_the_ruling_does_not_cover_by_a_globs_letter(self):
        # the ruling names one area; the item declares another one wholesale
        self.ruled("docs/**")
        self.declared("src/**")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)

    def test_both_label_spellings_are_read_together(self):
        """An emphasised outside line beside a plain inside one (the reader's 2).

        The two supported spellings of the label (`SCOPE:` and `**SCOPE:**`) are
        read by two readers, and the second one ran only when the first found
        nothing: an emphasised declaration outside the ruling disappeared behind
        a plain in-scope line and the item started.
        """
        self.ruled("docs/**")
        self.publish("## Implementation Plan\n"
                     "Status: APPROVED\n"
                     "**SCOPE:** vendor/lib.py\n"
                     "SCOPE: docs/notes.md\n"
                     "1. Read the fixture.\n")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertIn("vendor/lib.py", refused[0]["detail"], refused[0])
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")


class Inside(Base):
    """The twin: a declared path inside the ruling starts, and is not named."""

    def test_a_declared_path_inside_the_ruled_scope_starts(self):
        self.ruled("docs/**", "src/**")
        self.declared("src/app.py")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET],
                         (report.dispatch, report.pages))
        self.assertEqual(self.pages(report, closure_scope.SCOPE_OUTSIDE), [],
                         report.pages)
        self.assertEqual(self.named(report, UNDECLARED), [], report.named)


class Patterns(Base):
    """A declared pattern claims a set, not one file name (the reader's 3)."""

    def test_a_declared_pattern_the_ruling_does_not_cover_is_not_started(self):
        """`docs/*` names one level; `docs/**` names all of them below it.

        The shared matcher admits the pattern *string* under `docs/*` (it has no
        separator in it) while refusing `docs/sub/note.md`, a member of the very
        set the declaration names: one member's refusal is no licence for the
        set. The item starts on the shared answer today.
        """
        self.ruled("docs/*")
        self.declared("docs/**")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertIn("docs/**", refused[0]["detail"], refused[0])
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_a_declared_pattern_a_ruled_folder_covers_starts(self):
        # `<folder>/**` stands above the declaration's fixed front part
        self.ruled("docs/**")
        self.declared("docs/sub/**")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET],
                         (report.dispatch, report.pages))

    def test_the_same_pattern_starts(self):
        self.ruled("docs/**")
        self.declared("docs/**")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET],
                         (report.dispatch, report.pages))

    def test_a_root_wide_pattern_is_not_covered_by_a_folder(self):
        self.ruled("docs/**")
        self.declared("**")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)


class Spelling(Base):
    """One spelling is made the same on both sides (the reader's 4)."""

    def test_a_relative_dot_spelling_is_the_same_path(self):
        """`./docs/note.md` is `docs/note.md`: it started at the base, not here."""
        self.ruled("docs/**")
        self.declared(".//docs//note.md")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET],
                         (report.dispatch, report.pages))
        self.assertEqual(self.pages(report, closure_scope.SCOPE_OUTSIDE), [],
                         report.pages)

    def test_a_pattern_with_a_windows_spelling_is_the_same_pattern(self):
        self.ruled("docs/**")
        self.declared("docs\\sub\\**")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET],
                         (report.dispatch, report.pages))

    def test_a_spelling_that_climbs_out_is_outside(self):
        self.ruled("docs/**")
        self.declared("docs/../../etc/passwd")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")

    def test_an_absolute_path_is_outside(self):
        self.ruled("docs/**")
        self.declared("/etc/passwd")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], report.dispatch)


class Undeclared(Base):
    """An item that declares nothing starts as today, and the report names it."""

    def test_an_item_that_declares_nothing_starts_and_the_report_names_it(self):
        self.ruled("docs/**")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET], report.dispatch)
        facts = self.named(report, UNDECLARED)
        self.assertEqual(len(facts), 1, report.named)
        self.assertEqual(facts[0]["target"], TARGET, facts[0])
        self.assertEqual(facts[0]["subject"], TICKET, facts[0])
        # a record, not an ask: the owner is not paged for a plan that declares
        self.assertEqual(self.pages(report, UNDECLARED), [], report.pages)

    def test_the_unruled_item_that_declares_nothing_still_starts(self):
        # no ruling at all: nothing to compare, so the ticket's own rules run
        # and the item starts exactly as it did before this rule
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], [TARGET], report.dispatch)
        self.assertEqual(len(self.named(report, UNDECLARED)), 1, report.named)


class Unruled(Base):
    """A declared item the owner ruled no scope about cannot be shown inside."""

    def test_a_declared_item_with_no_scope_ruling_is_not_started(self):
        self.declared("docs/notes.md")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_RULING_MISSING], report.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")


class Unread(Base):
    """A read that failed is named, never "declares nothing" (the reader's 1)."""

    def test_a_plan_read_that_fails_is_named_and_never_undeclared(self):
        """One failed read, the same plan readable after it: no start, no fact.

        The later plan gate read the same home successfully, so before the repair
        the tick named the item `scope_undeclared` and opened its session: a
        transient read failure became a start on an item declaring an outside
        file. The fault is this gate's own, the item does not start in this tick,
        and the next tick asks again.
        """
        self.ruled("docs/**")
        self.declared("vendor/lib.py")
        tracker = self.governor._raw_tracker
        real = tracker.read_plan
        calls = {"read": 0}

        def fails_once(key):
            calls["read"] += 1
            if calls["read"] == 1:
                raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                           ifc.ADAPTER_UNKNOWN, key)
            return real(key)

        tracker.read_plan = fails_once
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual(self.named(report, UNDECLARED), [], report.named)
        self.assertEqual(self.pages(report, UNDECLARED), [], report.pages)
        self.assertEqual(len(refused), 1, report.dispatch)
        self.assertIn("plan", (refused[0].get("detail") or "").lower(),
                      refused[0])
        self.assertIn("read", (refused[0].get("detail") or "").lower(),
                      refused[0])
        self.assertEqual(self.sessions(), 0, "a start the plan cannot back ran")

    def test_the_next_tick_asks_again_and_judges_the_same_plan(self):
        """The failure is this tick's: the next read judges the declaration."""
        self.ruled("docs/**")
        self.declared("vendor/lib.py")
        tracker = self.governor._raw_tracker
        real = tracker.read_plan
        calls = {"read": 0}

        def fails_once(key):
            calls["read"] += 1
            if calls["read"] == 1:
                raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                           ifc.ADAPTER_UNKNOWN, key)
            return real(key)

        tracker.read_plan = fails_once
        first = self.tick(self.governor)
        self.assertEqual(self.answer(first)[0], [], first.dispatch)
        again = self.tick(self.governor)
        started, refused = self.answer(again)
        self.assertEqual(started, [], again.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], again.dispatch)
        self.assertEqual(self.sessions(), 0, "a refused item opened a session")


#: Fifty ready tickets, one lane allowed: the fixture of the read-count node.
READY_TICKETS = 50
#: One slot, so forty-nine of the fifty items cannot start.
CAP_ONE = dict(gov_kit.CAP, provider_max_in_flight=1)
#: The plan-home reads that tick made at the base `69e86d1f` (measured there, on
#: this fixture): the tick's own stages read each ready ticket twice, and the
#: plan gate of the item that started reads once. 2 * 50 + 1.
BASE_READS = 101


class OneRead(Base):
    """One plan read per item and tick, after the cheap gates (the reader's 5)."""

    def targets(self):
        """Fifty distinct ready tickets: nothing in the kit's own list, no edges."""
        out = []
        for number in range(1, READY_TICKETS + 1):
            ticket = "PROJ-%d" % (100 + number)
            body = dict(gov_kit.TARGET)
            body.update(key="t-%d" % number, lane="s7a/lane-%d" % number,
                        tracker_ticket=ticket, selection={"keys": [ticket]})
            out.append(body)
        return out

    def counted(self):
        """The tracker's own `read_plan`, counted: the tick's plan-home reads."""
        tracker = self.governor._raw_tracker
        real = tracker.read_plan
        calls = {"read": 0}

        def read_plan(key):
            calls["read"] += 1
            return real(key)

        tracker.read_plan = read_plan
        return calls

    def test_fifty_ready_tickets_and_one_slot_cost_no_extra_plan_read(self):
        """One lane starts; the forty-nine that cannot start cost no read.

        The gate read the plan home for every target before the cap was asked, so
        a tick that could start one lane made fifty extra reads -- each one a
        comment listing on a live tracker. The read belongs to the plan gate,
        which only items that can start ever reach.
        """
        self._gov = GovCase.governor(self, targets=self.targets(), cap=CAP_ONE)
        calls = self.counted()
        report = self.tick(self.governor)
        started = [one["target"] for one in report.dispatch["started"]]
        self.assertEqual(len(started), 1, report.dispatch)
        self.assertLessEqual(
            calls["read"], BASE_READS,
            "the tick read %d plan home(s) for %d ready tickets and one slot; "
            "the base gate read %d"
            % (calls["read"], READY_TICKETS, BASE_READS))


def die_after_the_refusal(config_path, plan_file):
    """The child of `test_a_kill_after_the_refusal_leaves_nothing_withdrawn`.

    It runs one shipped tick on the same store, and dies (`os._exit`) inside the
    scope gate, between the refusal it computed and the page it would write: the
    state a crash in the middle of this rule leaves behind.
    """
    import gov
    import plan_home
    import scope_gate
    import tick as tick_module
    body = json.loads(Path(config_path).read_text(encoding="utf-8"))
    gov.register("seats", lambda target, *, models=None, lock=None,
                 observed=None: {"ok": True,
                                 "model": (models or ["fake/one"])[0],
                                 "state": "passed", "reason": "the probe's",
                                 "lock": "checked" if lock is not None else "none",
                                 "observed": bool(observed)})
    governor = tick_module.Governor(body)
    text = Path(plan_file).read_text(encoding="utf-8")
    governor._raw_tracker.plans[TICKET] = ifc.PlanView(
        "comment:1", plan_home.digest_of(text), "v1", text)
    GovCase._settings_present(governor._raw_tracker, body.get("project"),
                              governor._raw_code_host)

    def refuse_then_die(governor_, target, code, subject, detail, report, at,
                        ticket=None):
        print(json.dumps({"code": code, "target": target.key}), flush=True)
        os._exit(9)

    scope_gate._page = refuse_then_die
    governor.run_tick()
    os._exit(0)


class Crash(Base):
    """A kill between the refusal and its page: nothing twice, nothing withdrawn."""

    def test_a_kill_after_the_refusal_leaves_nothing_withdrawn(self):
        import pages as pages_module
        self._gov = GovCase.governor(self, plans=False)
        self.ruled("docs/**")
        self.declared("vendor/lib.py")
        governor = self.governor
        plan_file = self.roots.tmp / "declared-plan.md"
        plan_file.write_text(self.plan, encoding="utf-8", newline="\n")
        config_path = self.roots.tmp / "kill-config.json"
        config_path.write_text(json.dumps(self.roots.config(
            repo_checkout=self.roots.checkout()[0])), encoding="utf-8")
        governor.close()                    # the child takes the mutex
        child = self.roots.tmp / "kill_after_refusal.py"
        child.write_text(
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "import test_s4_o65_scope_dispatch as probe\n"
            "probe.die_after_the_refusal(%r, %r)\n"
            % (str(_HERE), str(config_path), str(plan_file)), encoding="utf-8")
        run = subprocess.run([sys.executable, "-B", str(child)],
                             env=gov_kit.child_env(temp=self.roots.tmp),
                             cwd=str(self.roots.tmp), capture_output=True,
                             text=True, timeout=300)
        self.assertEqual(run.returncode, 9,
                         "child said: %s %s" % (run.stdout, run.stderr))
        said = [json.loads(line) for line in run.stdout.splitlines()
                if line.strip().startswith("{")]
        self.assertEqual([one["code"] for one in said],
                         [closure_scope.SCOPE_OUTSIDE], run.stdout)
        # the crash left no start behind, and the condition is not closed
        self.assertEqual(gov_kit.events(self.conn, entity_type="start_intent"),
                         [], "a killed refusal started something")
        self.assertEqual(pages_module.open_conditions(self.conn), [],
                         "a page was written the crash never delivered")

        # the next tick, in this process, refuses the same item and pages once
        again = GovCase.governor(self, plans=False)
        self._gov = again
        again._raw_tracker.plans[TICKET] = ifc.PlanView(
            "comment:1", plan_home_digest(self.plan), "v1", self.plan)
        second = self.tick(again)
        started, refused = self.answer(second)
        self.assertEqual(started, [], second.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.SCOPE_OUTSIDE], second.dispatch)
        self.assertEqual(len(self.pages(second, closure_scope.SCOPE_OUTSIDE)), 1,
                         second.pages)
        self.assertEqual(self.sessions(), 0, "the second tick started the item")
        open_now = pages_module.open_conditions(
            self.conn, code=closure_scope.SCOPE_OUTSIDE)
        self.assertEqual(len(open_now), 1, open_now)
        # and a third tick neither starts it nor posts a second page
        third = self.tick(again)
        self.assertEqual(self.answer(third)[0], [], third.dispatch)
        self.assertEqual(len(pages_module.open_conditions(
            self.conn, code=closure_scope.SCOPE_OUTSIDE)), 1, "a second condition")
        self.assertEqual(len(again._raw_tracker.comments.get(TICKET, [])), 1,
                         "one page per condition")


if __name__ == "__main__":
    unittest.main()
