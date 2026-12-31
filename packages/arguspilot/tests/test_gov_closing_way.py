#!/usr/bin/env python3
"""The whole way to Done, through real ticks (CLO-1): one question, one line.

Every case drives the shipped governor over the recorded platform (code host),
the durable tracker and real git, and reads what the process wrote. The owner is
the platform: a comment with the platform's numeric id and the owner account, as
the real tracker states one. Nothing here writes a governor record by hand: the
completion read-back is `dispatch.ask_done`, the receipts are
`gov/item_receipts.py`, the record is `ClosureRecord.issue`, the question is
`DoneGate.ask` with `owner_channel.done_page`'s text, the answer is the owner
channel's grant, and the transition is `DoneGate.close`.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_closing_way.py" -v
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

import test_gov_item_receipts as kit  # noqa: E402
from test_gov_item_receipts import Base as KitBase  # noqa: E402

import adapters  # noqa: E402
import dispatch  # noqa: E402
import done_ask  # noqa: E402
import durable_tracker  # noqa: E402
import gov_kit  # noqa: E402
import hosts  # noqa: E402
import interfaces as ifc  # noqa: E402
import platform_double  # noqa: E402
import tick as tick_module  # noqa: E402

TICKET = kit.TICKET
LANE = kit.LANE
BASE = kit.BASE
SPRINT = "s2"
NEXT_SPRINT = "s3"
A_TREE = "a" * 40
B_TREE = "b" * 40
MANIFEST = "m" * 64
OWNER = "5b10ac8d82e05b22cc7d4ef5"
MINE = "svc-agent"
ANSWER_ID = 5001


class ClosingBase(KitBase):
    """One prepared world: a merged ticket, a verdict, a session, the governor."""

    def setUp(self):
        super().setUp()
        self.number = None
        self.one = None

    # -- the platform -----------------------------------------------------
    def prepare(self, body=None, merged=True, verdict=True, sprint=SPRINT,
                child_sprint=None, root_sprint=True, dialect="github"):
        """The one platform, ticket and governor, ready for a real tick."""
        one, numbers = kit.platform()
        self.number = numbers["step/" + LANE]
        # the completion read-back is written while the PR is still open, as a
        # lane's close does; the merge is the platform's own act, later
        one.prs[self.number] = dict(one.prs[self.number], state="open",
                                    merge_sha=None)
        self.ticket(text=body, number=self.number)
        self.conn.execute("UPDATE tickets SET state='INTEGRATE' WHERE key=?",
                          (TICKET,))
        self.conn.commit()
        if verdict:
            self.record_verdict(sprint)
        if root_sprint:
            self.session("sid-7", sprint)
        else:
            self.session("sid-0", None)
        if child_sprint:
            self.session("sid-child", child_sprint, parent="sid-7" if
                         root_sprint else "sid-0")
        self.start_run(sid="sid-7" if root_sprint else "sid-child")
        governor = self.governor_for(one, dialect=dialect)
        self.tracker_state(governor, "INTEGRATE")
        governor.leases().acquire_slot(LANE, "sid-7", MINE, 14400)
        self.one = one
        if merged:
            self.merge()
        self.governor = governor
        return governor

    def governor_for(self, one, dialect="github"):
        documents = [dict(gov_kit.TARGET, key="t-7", lane=LANE, repo=kit.REPO,
                          tracker_ticket=TICKET, base_ref=BASE,
                          selection={"keys": [TICKET]})]
        body = self.roots.config(targets=documents, roster=[], cap=None,
                                 project=self.project(),
                                 policy=gov_kit.TARGET["data_policy"])
        if dialect == "bitbucket":
            host = hosts.BitbucketHost(platform_double.bitbucket(one), kit.REPO,
                                       principal="acc-gov")
        else:
            host = hosts.GitHubHost(platform_double.github(one), kit.REPO,
                                    principal=platform_double.APP)
        family = adapters.Adapters(
            "closing-way",
            durable_tracker.JsonTracker(str(self.tracker_path)), host, None)
        governor = tick_module.Governor(body, adapters=family)
        self.addCleanup(governor.close)
        governor._raw_tracker.author = MINE
        return governor

    def project(self):
        body = json.loads(json.dumps(gov_kit.PROJECT))
        body["tracker"].update({"kind": "jira", "owner": OWNER})
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def merge(self, number=None):
        """The platform merges the ticket's PR (its own act, not the governor's)."""
        self.one.merge_now(self.number if number is None else number)
        return self.one.prs[self.number]

    def tracker_state(self, governor, state):
        tracker = governor._raw_tracker
        seat = tracker.tickets[TICKET]
        tracker.tickets[TICKET] = ifc.TicketView(
            seat.key, state, seat.revision, title=seat.title, body=seat.body,
            dependencies=seat.dependencies)
        tracker._save()

    # -- the store --------------------------------------------------------
    def record_verdict(self, sprint=SPRINT, verdict_id=None):
        verdict_id = verdict_id or ("V-" + sprint)
        run = "RUN-" + sprint
        self.ledger.record_ab_run(self.conn, run + "-A", "A", A_TREE, MANIFEST,
                                  sprint=sprint, status="complete",
                                  at=kit.NOW)
        self.ledger.record_ab_run(self.conn, run + "-B", "B", B_TREE, MANIFEST,
                                  sprint=sprint, status="complete",
                                  at=kit.NOW)
        self.ledger.record_ab_run(self.conn, run + "-A2", "A", A_TREE, MANIFEST,
                                  sprint=sprint, status="complete",
                                  at=kit.NOW)
        self.ledger.record_verdict(
            self.conn, verdict_id=verdict_id, sprint=sprint,
            a_run=run + "-A", a_tree_sha=A_TREE, verdict="PASS",
            compared_paths=["pkg/a.py"], b_run=run + "-B", b_tree_sha=B_TREE,
            a_repeat_run=run + "-A2", planted_checked=1,
            items=[("I-" + sprint, "pkg/a.py", "same")], at=kit.NOW)

    def session(self, sid, sprint, parent=None):
        self.conn.execute(
            "INSERT OR REPLACE INTO sessions(sid, name, lane, sprint, "
            "parent_sid, state) VALUES(?,?,?,?,?,?)",
            (sid, sid, LANE, sprint, parent, "active"))
        self.conn.commit()
        self.conn.commit()

    def start_run(self, run_id="run-7", sid="sid-7"):
        self.ledger.open_run(self.conn, run_id, TICKET, at=kit.NOW)
        revision = self.ledger.current_revision(self.conn, "run", run_id)
        self.ledger.bind_run(self.conn, run_id, sid, "step/" + LANE, revision,
                             at=kit.NOW)

    # -- the shipped writers ----------------------------------------------
    def completion(self, governor, body=None, code_host=None):
        body = body or self.bodies[TICKET]
        return dispatch.ask_done(
            governor.store(), governor.store().connection(), TICKET,
            code_host=code_host or governor.code_host,
            leases=governor.leases(),
            repo=kit.REPO, base_ref=BASE, lane=LANE, branch="step/" + LANE,
            verified_sha=kit.HEAD, acceptance=body, at=kit.NOW)

    def answer(self, governor, line, comment_id=ANSWER_ID):
        tracker = governor._raw_tracker
        tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(str(comment_id), OWNER, "2026-12-26T01:00:00Z",
                        body=line))
        tracker._save()
        return line

    def done_line(self, governor):
        row = [one for one in (self.last.closing or {}).get("tickets", ())
               if one.get("ticket") == TICKET]
        self.assertTrue(row, self.last.closing)
        return done_ask.done_line(TICKET, row[0]["record"])

    # -- reads ------------------------------------------------------------
    def tick(self, governor):
        self.last = governor.run_tick()
        return self.last

    def row(self, report):
        rows = [one for one in (report.closing or {}).get("tickets", ())
                if one.get("ticket") == TICKET]
        self.assertTrue(rows, report.closing)
        return rows[0]

    def comments(self, governor, author=None):
        rows = list(governor._raw_tracker.read_comments(TICKET))
        if author is not None:
            rows = [one for one in rows if one.author_id == author]
        return rows

    def ticket_state(self):
        return self.rows("SELECT state FROM tickets WHERE key=?",
                         (TICKET,))[0]["state"]

    def tracker_ticket_state(self, governor):
        return governor._raw_tracker.read_ticket(TICKET).state


class Whole(ClosingBase):
    """Points 1-2: one question, one line, and the whole way to Done."""

    def drive(self):
        """The completion read-back, the merge, and the first real tick."""
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        self.assertEqual(first.refused, {}, first.refused)
        return governor, first

    def test_one_question_one_line(self):
        governor, first = self.drive()
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        self.assertEqual(asked["ask"], "CONFIRMED", asked)
        # exactly one question, in done_page's own words
        mine = self.comments(governor, MINE)
        questions = [one for one in mine
                     if "May %s be marked done?" % TICKET in (one.body or "")]
        self.assertEqual(len(questions), 1, [one.body for one in mine])
        body = questions[0].body or ""
        self.assertIn("The acceptance this record was issued for", body)
        self.assertIn(done_ask.done_line(TICKET, asked["record"]), body)
        self.assertNotIn("landed commit: ", body)      # not ask_body's shape
        # the ask's own row names its comment: that comment is the floor
        gate = self.rows("SELECT payload FROM events WHERE "
                         "entity_type='done_ask_gate' AND entity_id=?",
                         (TICKET,))
        self.assertEqual(len(gate), 1, gate)
        payload = json.loads(gate[0]["payload"])
        self.assertEqual(payload["comment_id"], questions[0].comment_id)
        self.assertEqual(payload["record_hash"], asked["record"])
        # no second question before the owner's line
        self.assertEqual(len([one for one in mine if "wait" in (one.body or "")
                              .lower() and "may" in (one.body or "").lower()]),
                         0, [one.body for one in mine])

    def test_the_whole_way_reaches_done(self):
        governor, first = self.drive()
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        self.answer(governor, self.done_line(governor))
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "DONE")
        self.assertEqual(self.tracker_ticket_state(governor), "DONE")
        # one question in the whole run, and the owner's one line
        mine = [one for one in self.comments(governor, MINE)
                if "May %s be marked done?" % TICKET in (one.body or "")]
        self.assertEqual(len(mine), 1, [one.body for one in mine])
        answers = [one for one in self.comments(governor, OWNER)
                   if (one.body or "").startswith("DONE ")]
        self.assertEqual(len(answers), 1, answers)
        # one transition was asked of the platform for this ticket
        transitions = self.rows(
            "SELECT intent_id, kind FROM remote_write_intents WHERE "
            "kind='status_write' AND target=?", (TICKET,))
        self.assertEqual(len(transitions), 1, transitions)


class MovedBase(ClosingBase):
    """Point 3: another PR merges between the question and the answer."""

    def another_merge(self, governor, one):
        """A second lane's PR merges into the same base, after the question."""
        branch = "step/8"
        head = "e" * 40
        one.commits[head] = {"tree": "tree-eight", "message": "another change",
                             "parents": [kit.HEAD]}
        one.trees["tree-eight"] = dict(one.trees[kit.TREE])
        one.trees["tree-eight"]["README.md"] = "blob-eight"
        one.blobs["blob-eight"] = b"the other\n"
        one.branches[branch] = head
        number = one.add_pr(branch, BASE, "the other change", "")
        one.merge_now(number)
        one.runs["run-eight"] = {
            "sha": head, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T11:00:00Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        return number

    def test_another_merge_between_the_question_and_the_answer_still_closes(self):
        governor = self.prepare(merged=False)
        one = self.one
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        record = asked["record"]
        self.another_merge(governor, one)
        self.answer(governor, done_ask.done_line(TICKET, record))
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "DONE")
        # the same record: the answer was not withdrawn and re-asked
        self.assertEqual(self.row(second)["record"], record, second.closing)
        asked_again = [one for one in self.comments(governor, MINE)
                       if "May %s be marked done?" % TICKET in (one.body or "")]
        self.assertEqual(len(asked_again), 1, [one.body for one in asked_again])


class Spent(ClosingBase):
    """Point 4: killed after the grant is spent, the next tick finishes once."""

    def test_killed_after_the_grant_the_next_tick_finishes_once(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        self.assertEqual(self.row(first)["state"], "asked", first.closing)
        self.answer(governor, self.done_line(governor))
        original = done_ask.DoneGate._spend_grant

        def killed(gate, ticket, record_hash, close_key):
            original(gate, ticket, record_hash, close_key)
            raise KeyboardInterrupt("killed after the grant was spent")
        done_ask.DoneGate._spend_grant = killed
        try:
            with self.assertRaises(KeyboardInterrupt):
                governor.run_tick()
        finally:
            done_ask.DoneGate._spend_grant = original
        # the grant is spent and nothing landed
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        self.assertEqual(self.tracker_ticket_state(governor), "INTEGRATE")
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "DONE")
        # one transition, not two
        transitions = self.rows(
            "SELECT intent_id FROM remote_write_intents WHERE "
            "kind='status_write' AND target=?", (TICKET,))
        self.assertEqual(len(transitions), 1, transitions)


class TextMoved(ClosingBase):
    """Point 5: the text changed after the owner's line: withdrawn, not closed."""

    def test_a_changed_text_withdraws_the_ask_and_does_not_close(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        self.answer(governor, done_ask.done_line(TICKET, asked["record"]))
        # the ticket's own words change after the owner's line
        tracker = governor._raw_tracker
        seat = tracker.tickets[TICKET]
        moved = kit.body(kit.PROOF,
                         [kit.ITEM_ONE + ", now with a second sentence",
                          kit.ITEM_TWO])
        tracker.tickets[TICKET] = ifc.TicketView(
            seat.key, seat.state, seat.revision + 1, title=seat.title,
            body=moved, dependencies=seat.dependencies)
        tracker._save()
        self.assertIn("second sentence", tracker.read_ticket(TICKET).body)
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "withdrawn", second.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        self.assertEqual(self.tracker_ticket_state(governor), "INTEGRATE")
        # the ask's own row says withdrawn, so no answer is read after it
        rows = self.rows("SELECT payload FROM events WHERE "
                         "entity_type='done_ask_gate' AND entity_id=? "
                         "ORDER BY seq", (TICKET,))
        states = [json.loads(one["payload"]).get("state") for one in rows]
        self.assertEqual(states[-1], "withdrawn", states)
        self.assertEqual([one for one in self.rows(
            "SELECT intent_id FROM remote_write_intents WHERE "
            "kind='status_write' AND target=?", (TICKET,))], [])


class RulingLate(ClosingBase):
    """Point 6: a ruling appears after the question: the record is stale."""

    def test_a_ruling_after_the_question_withdraws_and_does_not_close(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        self.answer(governor, done_ask.done_line(TICKET, asked["record"]))
        import definitional
        definitional.Definitional(governor.register()).record_definitional(
            ifc.DefinitionalRuling(
                ruling_id="RU-late", question="the rule for " + TICKET,
                owner_verbatim="the owner's late words",
                candidates=("a", "b"), measurement_script="m.py",
                measurement_script_sha256="0" * 64,
                measurement_script_commit="c" * 40))
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "withdrawn", second.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        # the record's acceptance text moved because the rule is now an item
        self.assertIn("acceptance text changed",
                      json.dumps(second.closing), second.closing)


class UnmetRule(ClosingBase):
    """Point 7: the close is the owner's proxy; an unmet rule refuses it."""

    def test_a_rule_item_without_its_proof_refuses_the_close(self):
        body = kit.body(["1: " + kit.NODE_ONE, "2: " + kit.AT_A])
        governor = self.prepare(body=body, merged=False)
        self.completion(governor)
        self.merge()
        import definitional
        definitional.Definitional(governor.register()).record_definitional(
            ifc.DefinitionalRuling(
                ruling_id="RU-1", question="the rule for " + TICKET,
                owner_verbatim="the owner's rule words",
                candidates=("a", "b"), measurement_script="m.py",
                measurement_script_sha256="0" * 64,
                measurement_script_commit="c" * 40))
        first = self.tick(governor)
        row = self.row(first)
        self.assertIn(row["state"],
                      ("receipts_waiting", "record_refused", "named"), row)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        self.assertEqual(self.tracker_ticket_state(governor), "INTEGRATE")
        self.assertEqual([one for one in self.comments(governor, MINE)
                          if "May %s be marked done?" % TICKET
                          in (one.body or "")], [])


class DoneCheap(ClosingBase):
    """Point 8: a DONE ticket costs one read."""

    def test_a_done_ticket_is_one_ledger_read_and_nothing_else(self):
        governor = self.prepare(merged=True)
        self.conn.execute("UPDATE tickets SET state='DONE' WHERE key=?",
                          (TICKET,))
        self.conn.commit()
        seen = []

        class Watch:
            def __init__(self, inner, name):
                self._inner = inner
                self._name = name

            def __getattr__(self, name):
                if name in ("read_ticket", "read_comments", "runs_for_commit",
                            "pr_state", "read_head"):
                    seen.append((self._name, name))
                return getattr(self._inner, name)

        governor._raw_tracker = Watch(governor._raw_tracker, "tracker")
        governor._raw_code_host = Watch(governor._raw_code_host, "host")
        # the full tick reports the ticket done and works it no further
        report = self.tick(governor)
        row = self.row(report)
        self.assertEqual(row["state"], "done", row)
        self.assertTrue(row.get("already"), row)
        self.assertEqual(row.get("reads"), ["ticket"], row)
        # and the stage on its own reads the ticket's state, nothing else
        seen.clear()
        import closing as closing_module
        body = closing_module.stage(governor)
        self.assertEqual([one["state"] for one in body["tickets"]], ["done"], body)
        self.assertEqual(seen, [], seen)


class OwnSprint(ClosingBase):
    """Point 9: the sprint is the ticket's own record, never a child's session."""

    def test_a_child_session_with_a_later_sprint_does_not_answer(self):
        governor = self.prepare(merged=False, child_sprint=NEXT_SPRINT)
        self.completion(governor)
        self.merge()
        report = self.tick(governor)
        row = self.row(report)
        # the ticket's own run names s2; a child's session says s3 and has no
        # verdict, so taking it would wait for a verdict that is not the ticket's
        self.assertEqual(row["state"], "asked", row)

    def test_only_a_child_session_is_no_sprint(self):
        governor = self.prepare(merged=False, root_sprint=False,
                                child_sprint=NEXT_SPRINT)
        self.completion(governor)
        self.merge()
        report = self.tick(governor)
        row = self.row(report)
        self.assertEqual(row["state"], "verdict_waiting", row)
        self.assertIn("the ticket's sprint", row["missing"])
class BranchGone(ClosingBase):
    """Point 1: the branch goes with the merge; a stated 404 is landed."""

    def test_a_deleted_branch_after_the_merge_still_closes(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        # the platform deletes the source branch when the PR merges
        self.one.branches.pop("step/" + LANE, None)
        import hosts
        gov_kit.refused(self, governor.code_host.read_head, "adapter_unknown",
                        "step/" + LANE)
        self.answer(governor, done_ask.done_line(TICKET, asked["record"]))
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "DONE")

    def test_a_branch_that_cannot_be_read_is_not_landed(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        self.assertEqual(self.row(first)["state"], "asked", first.closing)
        # a failed read that is not the platform's stated absence: unreadable
        self.one.branches.pop("step/" + LANE, None)
        inner = governor._raw_code_host

        class Blind:
            repo = inner.repo

            def __getattr__(self, name):
                return getattr(inner, name)

            def read_head(self, branch):
                raise ifc.InterfaceRefused("CodeHost", "read_head",
                                           ifc.ADAPTER_UNKNOWN,
                                           "the network did not answer")
        governor._raw_code_host = Blind()
        self.answer(governor, done_ask.done_line(TICKET, self.row(first)["record"]))
        second = self.tick(governor)
        row = self.row(second)
        self.assertIn(row["state"], ("named", "record_refused", "withdrawn"),
                      second.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
class Squash(ClosingBase):
    """Point 2: a squash merge leaves the branch at the PR's head, not behind."""

    def squash(self):
        """The platform's squash: a new commit of the same tree, the branch kept."""
        squash = "5" * 40
        self.one.commits[squash] = {"tree": kit.TREE, "message": "the change",
                                    "parents": [platform_double.BASE_SHA]}
        number = self.number
        self.one.prs[number] = dict(self.one.prs[number], state="merged",
                                    merge_sha=squash)
        self.one.branches[kit.BASE] = squash
        self.one.runs["run-squash"] = {
            "sha": squash, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-24T12:00:00Z",
            "jobs": [{"name": "suites", "conclusion": "success"}]}
        return squash

    def test_a_squash_merge_still_closes(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.squash()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        # the branch still stands at the PR head: the merge is the PR's
        self.answer(governor, done_ask.done_line(TICKET, asked["record"]))
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "DONE")

    def test_a_commit_pushed_after_the_merge_is_the_residual(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.squash()
        late = "6" * 40
        self.one.commits[late] = {"tree": "tree-late", "message": "after",
                                  "parents": [kit.HEAD]}
        self.one.trees["tree-late"] = {"README.md": "blob-late"}
        self.one.branches["step/" + LANE] = late
        first = self.tick(governor)
        row = self.row(first)
        self.assertIn(row["state"], ("named", "record_refused"), first.closing)
        self.assertIn(late, json.dumps(row), row)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
class WrongRepo(ClosingBase):
    """Point 3: the ticket's own target answers; the first target never does."""

    class Spy:
        def __init__(self, inner, seen):
            self._inner = inner
            self._seen = seen
            self.repo = getattr(inner, "repo", "")

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def runs_for_commit(self, repo, sha):
            self._seen.append(("runs", repo))
            return self._inner.runs_for_commit(repo, sha)

        def compare(self, base_ref, head_ref):
            self._seen.append(("compare", base_ref, head_ref))
            return self._inner.compare(base_ref, head_ref)

    def second_target(self, governor):
        """The ticket's own target is the second of two, on another repository."""
        other = dict(gov_kit.TARGET, key="t-1", lane="1",
                     repo=platform_double.REPO, tracker_ticket="DEMO-99",
                     base_ref=BASE, selection={"keys": ["DEMO-99"]})
        mine = dict(gov_kit.TARGET, key="t-" + LANE, lane=LANE,
                    repo="example/other", tracker_ticket=TICKET,
                    base_ref=BASE, selection={"keys": [TICKET]})
        governor.targets = [other, mine]
        return mine

    def test_the_tickets_own_target_supplies_repo_and_base(self):
        governor = self.prepare(merged=False)
        self.second_target(governor)
        seen = []
        governor._raw_code_host = self.Spy(governor._raw_code_host, seen)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        self.assertEqual(self.row(first)["state"], "asked", first.closing)
        # every run read for this ticket named its own repository
        repos = [one[1] for one in seen if one[0] == "runs"]
        self.assertIn("example/other", repos, seen)
        self.assertNotIn(platform_double.REPO, repos, seen)

    def test_a_ticket_with_no_target_of_its_own_is_named(self):
        governor = self.prepare(merged=False)
        # two targets, neither covering this ticket
        governor.targets = [dict(gov_kit.TARGET, key="t-1", lane="1",
                                 repo=platform_double.REPO,
                                 tracker_ticket="DEMO-98", base_ref=BASE,
                                 selection={"keys": ["DEMO-98"]}),
                            dict(gov_kit.TARGET, key="t-2", lane="2",
                                 repo=platform_double.REPO,
                                 tracker_ticket="DEMO-99", base_ref=BASE,
                                 selection={"keys": ["DEMO-99"]})]
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        row = self.row(first)
        self.assertIn(row["state"], ("named", "record_refused"), first.closing)
        self.assertIn("target", json.dumps(row).lower(), row)
        self.assertEqual([one for one in self.comments(governor, MINE)
                          if "May %s be marked done?" % TICKET
                          in (one.body or "")], [])
        self.assertEqual(self.ticket_state(), "INTEGRATE")
class Worktree(ClosingBase):
    """Point 3b: the lane's folder, where it stands, gives the local head and dirt."""

    def folder(self, governor):
        """A real git folder at the lane's own path (the fixture plays git)."""
        import lane_workspace
        root = Path(self.roots.tmp) / "wt"
        os.environ["BVH_PATH_WT"] = str(root)
        lane_workspace._root.cache_clear() if hasattr(
            lane_workspace._root, "cache_clear") else None
        path = Path(lane_workspace.folder_path(governor, LANE))
        path.mkdir(parents=True, exist_ok=True)
        for args in (("init", "-q"), ("config", "user.name", "lane"),
                     ("config", "user.email", "lane@example.invalid")):
            subprocess.run(["git", "-C", str(path)] + list(args),
                           capture_output=True, text=True, timeout=60)
        (path / "README.md").write_text("the lane\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "-A"],
                       capture_output=True, text=True, timeout=60)
        subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "the lane"],
                       capture_output=True, text=True, timeout=60)
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=60
                              ).stdout.strip()
        return path, head

    def test_the_folders_head_and_dirt_are_read_from_it(self):
        governor = self.prepare(merged=False)
        import closing as closing_module
        target = closing_module._target_of(governor, TICKET)
        path, head = self.folder(governor)
        got, dirty = closing_module._local_state(governor, target)
        self.assertEqual(got, head, (got, head))
        self.assertFalse(dirty)
        (path / "README.md").write_text("changed\n", encoding="utf-8")
        got, dirty = closing_module._local_state(governor, target)
        self.assertTrue(dirty, "a changed file is dirt")
class AskedAgain(ClosingBase):
    """Point 4: asked, withdrawn, asked again is a new question, answerable."""

    def test_a_second_ask_is_a_new_question_and_the_old_line_does_not_count(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        record = asked["record"]
        # the owner's line arrives before the withdrawal
        self.answer(governor, done_ask.done_line(TICKET, record), comment_id=6001)
        # the ticket's words move (the record moves) and are moved back
        tracker = governor._raw_tracker
        seat = tracker.tickets[TICKET]
        moved = kit.body(kit.PROOF,
                         [kit.ITEM_ONE + ", now changed", kit.ITEM_TWO])
        tracker.tickets[TICKET] = ifc.TicketView(
            seat.key, seat.state, seat.revision + 1, title=seat.title,
            body=moved, dependencies=seat.dependencies)
        tracker._save()
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "withdrawn", second.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        back = kit.body(kit.PROOF, [kit.ITEM_ONE, kit.ITEM_TWO])
        seat = tracker.tickets[TICKET]
        tracker.tickets[TICKET] = ifc.TicketView(
            seat.key, seat.state, seat.revision + 1, title=seat.title,
            body=back, dependencies=seat.dependencies)
        tracker._save()
        # the completion read-back, again, as the lane reports it once more
        # (the platform's own answer: the PR as it stood when the lane closed)
        inner = governor._raw_code_host
        number = self.number

        class Standing:
            repo = inner.repo

            def __getattr__(self, name):
                return getattr(inner, name)

            def pr_state(self, value):
                import dataclasses
                return dataclasses.replace(inner.pr_state(value), state="open")

            def list_prs(self, base_ref):
                import dataclasses
                return [dataclasses.replace(inner.pr_state(number),
                                            state="open")]
        self.completion(governor, code_host=Standing())
        third = self.tick(governor)
        row = self.row(third)
        self.assertEqual(row["state"], "asked", third.closing)
        # S4-O10 (r28): the text changed after the first record was issued, so
        # that record was cleared (plan 143) and it stays cleared; the question
        # is asked again with a **new** record, and the old line does not count
        self.assertNotEqual(row["record"], record, row)
        self.assertNotEqual(row["record"], "", row)
        self.assertNotEqual(row["ask"], "already", row)
        # a second question: two distinct governor questions, the first not resent
        questions = [one for one in self.comments(governor, MINE)
                     if "May %s be marked done?" % TICKET in (one.body or "")]
        self.assertEqual(len(questions), 2, [one.body for one in questions])
        rows = self.rows("SELECT payload FROM events WHERE "
                         "entity_type='done_ask_gate' AND entity_id=? "
                         "ORDER BY seq", (TICKET,))
        bodies = [json.loads(one["payload"]) for one in rows]
        asked_rows = [body for body in bodies
                      if body.get("state") != "withdrawn"]
        withdrawn = [body for body in bodies
                     if body.get("state") == "withdrawn"]
        self.assertEqual([body.get("occurrence") for body in asked_rows],
                         [1, 1], bodies)
        self.assertEqual([body.get("state") for body in asked_rows],
                         ["open", "open"], bodies)
        self.assertEqual([body.get("occurrence") for body in withdrawn],
                         [1], bodies)
        # the line written before the withdrawal does not count for this
        # question: it names the record that was cleared
        fourth = self.tick(governor)
        self.assertEqual(self.row(fourth)["state"], "asked", fourth.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        # the owner answers the second question -- its own record -- and it closes
        self.answer(governor, done_ask.done_line(TICKET, row["record"]),
                    comment_id=6002)
        fifth = self.tick(governor)
        self.assertEqual(self.row(fifth)["state"], "done", fifth.closing)
        self.assertEqual(self.ticket_state(), "DONE")
        transitions = self.rows(
            "SELECT intent_id FROM remote_write_intents WHERE "
            "kind='status_write' AND target=?", (TICKET,))
        self.assertEqual(len(transitions), 1, transitions)
class LocalAhead(ClosingBase):
    """Correction 1: a folder holding a later commit is not landed."""

    def folder(self, governor):
        import lane_workspace
        root = Path(self.roots.tmp) / "wt"
        os.environ["BVH_PATH_WT"] = str(root)
        path = Path(lane_workspace.folder_path(governor, LANE))
        path.mkdir(parents=True, exist_ok=True)
        for args in (("init", "-q"), ("config", "user.name", "lane"),
                     ("config", "user.email", "lane@example.invalid")):
            subprocess.run(["git", "-C", str(path)] + list(args),
                           capture_output=True, text=True, timeout=60)
        (path / "README.md").write_text("unpushed work\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "-A"],
                       capture_output=True, text=True, timeout=60)
        subprocess.run(["git", "-C", str(path), "commit", "-q", "-m",
                        "not landed"], capture_output=True, text=True,
                       timeout=60)
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=60
                              ).stdout.strip()

    def test_a_folder_at_a_commit_the_base_does_not_know_is_not_landed(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.assertEqual(asked["state"], "asked", asked)
        # the platform deletes the branch with the merge; the lane's folder
        # stands at a commit that is neither the PR's head nor in the base
        self.one.branches.pop("step/" + LANE, None)
        local = self.folder(governor)
        self.answer(governor, done_ask.done_line(TICKET, asked["record"]))
        second = self.tick(governor)
        row = self.row(second)
        self.assertIn(row["state"], ("record_refused", "named"), second.closing)
        self.assertIn(local, json.dumps(row), row)
        self.assertEqual(self.ticket_state(), "INTEGRATE")

    def test_a_dirty_folder_is_not_landed(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        asked = self.row(first)
        self.one.branches.pop("step/" + LANE, None)
        local = self.folder(governor)
        import lane_workspace
        path = Path(lane_workspace.folder_path(governor, LANE))
        (path / "README.md").write_text("changed again\n", encoding="utf-8")
        self.answer(governor, done_ask.done_line(TICKET, asked["record"]))
        second = self.tick(governor)
        row = self.row(second)
        self.assertIn(row["state"], ("record_refused", "named"), second.closing)
        self.assertIn(local, json.dumps(row), row)
        self.assertEqual(self.ticket_state(), "INTEGRATE")


class ShortHash(ClosingBase):
    """Correction 2: Bitbucket states the PR head in twelve characters."""

    def short_host(self, governor):
        """A Bitbucket host whose PR view states the head as the platform does."""
        inner = platform_double.bitbucket_treeful(self.one, principal="acc-gov")
        number = self.number

        class Short:
            repo = inner.repo

            def __getattr__(self, name):
                return getattr(inner, name)

            def pr_state(self, value):
                import dataclasses
                view = inner.pr_state(value)
                full = str(getattr(view, "head_sha", "") or "")
                return dataclasses.replace(view, head_sha=full[:12])

            def commit_of(self, rev):
                full = str(inner.pr_state(number).head_sha or "")
                if str(rev) == full[:12] or str(rev) == full:
                    return full
                return inner.commit_of(rev)
        governor._raw_code_host = Short()

    def test_a_short_head_hash_on_a_squash_still_closes(self):
        governor = self.prepare(merged=False, dialect="bitbucket")
        self.completion(governor)
        Squash.squash(self)
        self.short_host(governor)
        first = self.tick(governor)
        self.assertEqual(self.row(first)["state"], "asked", first.closing)
        self.answer(governor, done_ask.done_line(TICKET, self.row(first)["record"]))
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "DONE")
class SameLine(ClosingBase):
    """READ7-C F1: the same line twice is the same yes; a different word stops."""

    def asked(self):
        governor = self.prepare(merged=False)
        self.completion(governor)
        self.merge()
        first = self.tick(governor)
        self.assertEqual(self.row(first)["state"], "asked", first.closing)
        return governor, self.row(first)["record"]

    def grants(self):
        return self.rows("SELECT id, scope, source_id, state, action_id, "
                         "consumed_at FROM grants")

    def test_the_same_line_twice_closes_on_the_newest(self):
        governor, record = self.asked()
        line = done_ask.done_line(TICKET, record)
        self.answer(governor, line, comment_id=7001)
        self.answer(governor, line, comment_id=7002)
        second = self.tick(governor)
        self.assertEqual(self.row(second)["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "DONE")
        # one live grant for the scope: the later comment replaced the source.
        # S4-O20 (536181c2, READ7-C F1): a replaced grant is *spent*, not moved
        # to a state of its own (the frozen state table has none) -- it stays
        # active and says by `consumed_at`/`action_id` which act took it, so a
        # live grant is one no act has spent.
        live = [one for one in self.grants()
                if one["state"] == "active" and not one["consumed_at"]]
        self.assertLessEqual(len(live), 1, live)
        # the Done went out on the owner's newest line
        transitions = self.rows(
            "SELECT intent_id FROM remote_write_intents WHERE "
            "kind='status_write' AND target=?", (TICKET,))
        self.assertEqual(len(transitions), 1, transitions)
        # one live grant on the scope: the second identical line does not leave
        # a second approval standing (the later comment replaces the source)
        live = [one for one in self.grants()
                if one["state"] == "active" and not one["action_id"]]
        self.assertLessEqual(len(live), 1, self.grants())

    def test_a_different_later_word_stops_the_close_and_pages_once(self):
        governor, record = self.asked()
        self.answer(governor, done_ask.done_line(TICKET, record),
                    comment_id=7001)
        self.answer(governor, "HOLD %s" % TICKET, comment_id=7002)
        second = self.tick(governor)
        row = self.row(second)
        self.assertIn(row["state"], ("record_refused", "named"), second.closing)
        self.assertIn("owner_spoke_again", json.dumps(row), row)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        # paged once: the first page stands, and a second tick adds none
        pages = [one for one in self.rows("SELECT payload FROM events WHERE "
                                          "entity_type='page'")
                 if "owner_spoke_again" in (one["payload"] or "")]
        self.assertEqual(len(pages), 1, pages)
        third = self.tick(governor)
        pages = [one for one in self.rows("SELECT payload FROM events WHERE "
                                          "entity_type='page'")
                 if "owner_spoke_again" in (one["payload"] or "")]
        self.assertEqual(len(pages), 1, pages)

    def test_a_line_edited_after_it_was_read_stops_the_close(self):
        governor, record = self.asked()
        self.answer(governor, done_ask.done_line(TICKET, record),
                    comment_id=7001)
        # the owner's line is read, and edited before the close
        tracker = governor._raw_tracker
        rows = tracker.comments[TICKET]
        for index, one in enumerate(rows):
            if one.comment_id == "7001":
                rows[index] = ifc.Comment(
                    "7001", one.author_id, one.at,
                    body="DONE %s %s" % (TICKET, "0" * 64))
        tracker._save()
        second = self.tick(governor)
        row = self.row(second)
        # the edited line is not the line: nothing closes, and the question waits
        self.assertIn(row["state"], ("asked", "record_refused", "named"),
                      second.closing)
        self.assertNotEqual(row["state"], "done", second.closing)
        self.assertEqual(self.ticket_state(), "INTEGRATE")
        self.assertEqual([one for one in self.rows(
            "SELECT intent_id FROM remote_write_intents WHERE "
            "kind='status_write' AND target=?", (TICKET,))], [])
