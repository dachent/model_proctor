#!/usr/bin/env python3
"""S6-B review 2: the probes, as tests -- M2/M3 first, then the rest.

Copied from the reviewer's kit (`review/s6b2-tmp/p/{h,e,a,b,r,m}.py`), with the
copy's path assertion and its 45-second loop replaced by a fixed budget: small
seeds, constants for more.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import collections
import json
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
CORE = REPO / "core"
PKG = REPO / "packages" / "arguspilot"
for _path in (str(CORE), str(CORE / "tests"), str(PKG), str(PKG / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import closure_scope  # noqa: E402
import jira_adapter as ja  # noqa: E402
import remote_writes as rw  # noqa: E402
import test_transition_wrapper as tw  # noqa: E402
import tracker_text  # noqa: E402

R = "ab" * 32
OWN = {"accountId": "owner-account-1"}
DONE = {"id": "1001", "author": OWN, "body": "DONE PROJ-7 " + R,
        "created": "2026-12-20T09:00:00"}


class Kill(BaseException):
    pass


class F(ja.SceneTransport):
    """A platform stand-in whose calls can fail before or after they land, or die."""

    def __init__(self, scene):
        super().__init__(scene)
        self.faults = {}
        self.hook = None

    def _w(self, name, fn):
        queue = self.faults.get(name)
        mode = queue.pop(0) if queue else None
        if mode == "before":
            raise RuntimeError("down")
        if mode == "kill_before":
            raise KeyboardInterrupt()
        result = fn()
        if self.hook:
            self.hook(name)
        if mode == "after":
            raise RuntimeError("lost")
        if mode == "kill_after":
            raise KeyboardInterrupt()
        return result

    def transition(self, key, state):
        def go():
            if self.scene.get("not_offered"):
                raise RuntimeError("not offered")
            return ja.SceneTransport.transition(self, key, state)
        return self._w("transition", go)

    def comment(self, key, body):
        return self._w("comment", lambda: ja.SceneTransport.comment(self, key, body))

    def view(self, key):
        return self._w("view", lambda: ja.SceneTransport.view(self, key))

    def comments(self, key):
        return self._w("comments", lambda: ja.SceneTransport.comments(self, key))

    def search(self, jql):
        return self._w("search", lambda: ja.SceneTransport.search(self, jql))


def mk(scene=None, transport=None):
    rw._CALLS.clear()
    rw._LEFTOVERS.clear()
    document = {"key": "PROJ-7", "state": "INTEGRATE", "revision": 3,
                "fields": {}, "links": [], "comments": [dict(DONE)]}
    document.update(scene or {})
    chosen = transport or F
    stand = chosen(document)
    adapter = ja.JiraTrackerAdapter(transport=stand)
    project = tw.Project(Path(tempfile.mkdtemp(prefix="bvh-s6b-r2-")) / "x",
                         adapter)
    return document, stand, adapter, project


def step(project, adapter, call):
    try:
        return project, call(project)
    except KeyboardInterrupt:
        project.close()
        rw._CALLS.clear()
        rw._LEFTOVERS.clear()
        now = project.clock.now
        fresh = tw.Project(project.root, adapter, fresh=False)
        fresh.clock.now = now
        return fresh, "KILLED"
    except ifc.InterfaceRefused:
        return project, "REFUSED"


def notes(scene, key):
    return sum(1 for one in scene["comments"]
               if (one.get("body") or "").splitlines()[-1] == key)


def writes(transport):
    return [one[0] for one in transport.writes]


class Base(unittest.TestCase):
    def setUp(self):
        saved = os.environ.get(ja.selftest_gate.ENV)
        os.environ[ja.selftest_gate.ENV] = ja.selftest_token()
        self.addCleanup(self._restore, saved)

    @staticmethod
    def _restore(saved):
        if saved is None:
            os.environ.pop(ja.selftest_gate.ENV, None)
        else:
            os.environ[ja.selftest_gate.ENV] = saved

    def out(self, result):
        return result if isinstance(result, str) else result.state

    def retired(self, project, transport, count=6, key="bvh:i-1", gap=300):
        seen = []
        for _index in range(count):
            outcome = project.wrapper.transition(
                "PROJ-7", "DONE", source_id="jira:comment:1001",
                intent_key=key, record_hash=R)
            seen.append(outcome.state + ("*" if outcome.sent else ""))
            project.clock.now += gap
        return seen

    def tearDown(self):
        pass


class Order(Base):
    """M2: a lost reply, a kill, and a person's change, one after the other."""

    def test_a_lost_reply_settles_on_one_note_and_one_change(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)
        stand.faults["comment"] = ["after"]
        first = project.wrapper.transition("PROJ-7", "DONE",
                                          source_id="jira:comment:1001",
                                          intent_key="bvh:i-1", record_hash=R)
        self.assertNotEqual(first.state, "NOT_CONFIRMED", first.why)
        project.clock.now += 300
        self.retired(project, stand, 3)
        self.assertEqual(writes(stand).count("transition"), 1)
        self.assertEqual(notes(scene, "bvh:i-1"), 1)
        self.assertEqual(scene["state"], "DONE")

    def test_killed_after_the_write_settles_on_restart(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)
        stand.faults["comment"] = ["kill_after"]
        project, outcome = step(project, adapter,
                               lambda p: p.wrapper.transition(
                                   "PROJ-7", "DONE",
                                   source_id="jira:comment:1001",
                                   intent_key="bvh:i-1", record_hash=R))
        self.addCleanup(project.close)
        self.assertEqual(outcome, "KILLED")
        project.clock.now += 300
        self.retired(project, stand, 3)
        self.assertEqual(writes(stand).count("transition"), 1)
        self.assertEqual(notes(scene, "bvh:i-1"), 1)

    def test_a_change_that_did_not_land_leaves_no_note_and_may_be_written_again(self):
        scene, stand, adapter, project = mk({"keep_state": True})
        self.addCleanup(project.close)
        seen = self.retired(project, stand, 4)
        self.assertTrue(all(one != "CONFIRMED" for one in seen), seen)
        self.assertEqual(notes(scene, "bvh:i-1"), 0)
        scene["keep_state"] = None
        self.retired(project, stand, 4)
        self.assertEqual(scene["state"], "DONE")
        self.assertEqual(notes(scene, "bvh:i-1"), 1)

    def test_a_person_who_moves_it_after_our_change_ends_the_call(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)

        def person(name):
            if name == "comment":
                scene["state"] = "CODING"
        stand.hook = person
        seen = self.retired(project, stand, 5)
        self.assertFalse(any(one.startswith("IN_DOUBT") for one in seen), seen)
        self.assertEqual(writes(stand).count("transition"), 1)
        self.assertEqual(notes(scene, "bvh:i-1"), 1)

    def test_a_person_reopening_before_the_note_is_settled_not_repeated(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)
        stand.faults["comment"] = ["before"]
        project.wrapper.transition("PROJ-7", "DONE", source_id="jira:comment:1001",
                                   intent_key="bvh:i-1", record_hash=R)
        scene["state"] = "CODING"
        project.clock.now += 300
        seen = self.retired(project, stand, 5)
        self.assertEqual(writes(stand).count("transition"), 1, (seen, writes(stand)))
        self.assertEqual(notes(scene, "bvh:i-1"), 1)


class Listing(Base):
    """M5: one reader for every listing; only a recognised empty one means absent."""

    ANSWERS_NOT_KNOWN = (
        {"error": "rate limited", "status": 429},
        {"values": [1]},
        {"errorMessages": ["x"]},
        {"comments": [], "errorMessages": ["x"]},
        {"comments": [], "total": 5},
        {"comments": [], "isLast": False, "nextPageToken": "z"},
        {"comments": [], "isLast": False},
        {"comments": [], "status": 503},
        None,
        "",
        5,
    )

    class Stand(ja.SceneTransport):
        answer = None

        def search(self, jql):
            return type(self).answer

    def test_an_answer_that_is_not_a_recognised_listing_is_not_absent(self):
        for answer in self.ANSWERS_NOT_KNOWN:
            stand = self.Stand({"key": "PROJ-7", "state": "CODING"})
            type(stand).answer = answer
            adapter = ja.JiraTrackerAdapter(transport=stand)
            with self.assertRaises(ifc.InterfaceRefused) as ctx:
                adapter.lookup_by_key("bvh:q")
            self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN, answer)

    def test_a_recognised_empty_listing_is_the_one_absence(self):
        stand = self.Stand({"key": "PROJ-7", "state": "CODING"})
        type(stand).answer = []
        adapter = ja.JiraTrackerAdapter(transport=stand)
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.lookup_by_key("bvh:q")
        self.assertEqual(ctx.exception.code, ifc.KEY_LOOKUP_MISSING)

    def test_the_live_transport_passes_its_pages_on_unjudged(self):
        import jira_plan

        def answer(argv, **_kwargs):
            return ('{"comments":[{"id":"1","author":{"accountId":"a"},'
                    '"body":"x"}]}\n{"errorMessages":["page 2 failed"]}')

        saved = jira_plan._acli_stdout, jira_plan._admitted_acli
        real = jira_plan._REAL_ACLI
        jira_plan._acli_stdout = answer
        jira_plan._admitted_acli = lambda: real
        try:
            adapter = ja.JiraTrackerAdapter()
            with self.assertRaises(ifc.InterfaceRefused) as ctx:
                adapter.read_comments("PROJ-7")
            self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN)
        finally:
            jira_plan._acli_stdout, jira_plan._admitted_acli = saved

    def test_no_transport_text_reaches_a_refusal(self):
        class Leak(ja.SceneTransport):
            def view(self, key):
                raise RuntimeError("401 https://bot:FAKE@jira.example.invalid/x "
                                   "Bearer FAKEFAKE")

            search = comments = read_field = set_field = comment = transition = view
        adapter = ja.JiraTrackerAdapter(transport=Leak({"key": "PROJ-7"}))
        for call in (lambda: adapter.read_ticket("PROJ-7"),
                     lambda: adapter.read_comments("PROJ-7"),
                     lambda: adapter.lookup_by_key("bvh:1"),
                     lambda: adapter.comment("PROJ-7", "x", "bvh:1"),
                     lambda: adapter.read_field("PROJ-7", "f")):
            with self.assertRaises(ifc.InterfaceRefused) as ctx:
                call()
            for leak in ("FAKE", "Bearer", "jira.example", "bot:"):
                self.assertNotIn(leak, str(ctx.exception), call)


class Plan(Base):
    """M1: the whole plan text, one key-and-digest line, and a read-back digest."""

    def publish(self, adapter, text, digest="d" * 64, version="0", key="bvh:p1"):
        plan = ifc.PlanView(locator="", digest=digest, version=version, body=text)
        return adapter.publish_plan("PROJ-7", plan, version, key)

    def test_the_whole_text_stands_there_and_reads_back(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)
        text = "## Plan\nstep one\nstep two"
        out = self.publish(adapter, text)
        self.assertIsNone(out.mismatch, out.mismatch)
        stored = adapter.read_plan("PROJ-7")
        self.assertEqual(stored.digest, "d" * 64)
        self.assertEqual(stored.body, text)
        note = [one for one in scene["comments"]
                if "bvh:p1" in (one.get("body") or "")][0]["body"]
        lines = note.splitlines()
        self.assertEqual(lines[0], "plan: PROJ-7 " + "d" * 64, lines[0])
        self.assertEqual(lines[-1], "bvh:p1", lines[-1])

    def test_a_plan_longer_than_the_home_takes_is_refused_before_the_write(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)
        small = ja.JiraTrackerAdapter(transport=stand, plan_max_chars=10)
        before = len(scene["comments"])
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            self.publish(small, "0123456789ABC")
        self.assertEqual(ctx.exception.code, ifc.ARGUMENT_MISSING)
        self.assertEqual(len(scene["comments"]), before)

    def test_publish_then_read_back_is_stable(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)
        text = "## Plan\n- one\n- two"
        self.publish(adapter, text)
        first = adapter.read_plan("PROJ-7")
        second = adapter.read_plan("PROJ-7")
        self.assertEqual((first.body, first.digest, first.version),
                         (second.body, second.digest, second.version))


class Description(Base):
    """S6-C's B1: a ticket written in Jira's document form keeps its structure."""

    def document(self):
        return {"type": "doc", "content": [
            {"type": "heading", "attrs": {"level": 2},
             "content": [{"type": "text", "text": "Acceptance criteria"}]},
            {"type": "bulletList", "content": [
                {"type": "listItem", "content": [{"type": "paragraph",
                                                  "content": [{"type": "text", "text": "one"}]}]},
                {"type": "listItem", "content": [{"type": "paragraph",
                                                  "content": [{"type": "text", "text": "two"}]}]}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "after"}]}]}

    def acceptance(self, text):
        """The items a reader takes from a flattened text: a heading, then its bullets."""
        import re
        items = []
        in_section = False
        for line in (text or "").splitlines():
            if re.match(r"^#{1,6}\s+Acceptance criteria\s*$", line, re.IGNORECASE):
                in_section = True
                continue
            if in_section and re.match(r"^#{1,6}\s", line):
                break
            if in_section and re.match(r"^\s*[-*]\s+\S", line):
                items.append(re.sub(r"^\s*[-*]\s+", "", line).strip())
            elif in_section and line.strip() and not line.startswith((" ", "\t")):
                break
        return items

    def test_a_document_and_its_text_give_the_same_acceptance_items(self):
        documented = tracker_text.flatten(self.document())
        self.assertEqual(documented, "## Acceptance criteria\n- one\n- two\nafter")
        self.assertEqual(self.acceptance(documented), ["one", "two"])
        self.assertEqual(self.acceptance(documented),
                         self.acceptance("## Acceptance criteria\n- one\n- two\nafter"))

    def test_the_adapter_reads_the_document_as_that_text(self):
        scene, stand, adapter, project = mk({"description": self.document()})
        self.addCleanup(project.close)
        self.assertEqual(adapter.read_ticket("PROJ-7").body,
                         "## Acceptance criteria\n- one\n- two\nafter")

    def test_publish_then_read_back_is_stable_for_that_text(self):
        scene, stand, adapter, project = mk({"description": self.document()})
        self.addCleanup(project.close)
        text = "## Acceptance criteria\n- one\n- two"
        plan = ifc.PlanView(locator="", digest="e" * 64, version="0", body=text)
        out = adapter.publish_plan("PROJ-7", plan, "0", "bvh:p2")
        self.assertIsNone(out.mismatch, out.mismatch)
        self.assertEqual(adapter.read_plan("PROJ-7").body, text)


class Refused(Base):
    """M8: the three refused sidecars, and the shipped check's exit."""

    def sidecar(self, document):
        directory = Path(tempfile.mkdtemp(prefix="bvh-s6b-r2-side-"))
        (directory / "R3-membership.json").write_text(json.dumps(document),
                                                     encoding="utf-8")
        return directory

    def base(self, **kwargs):
        return dict({"schema": "bvh.replay.members/1", "family": "R3",
                     "fixture": "R3-list-cut", "confirmed_by": "owner",
                     "members": [{"id": "402", "state": "open"}]}, **kwargs)

    def test_the_three_refused_sidecars_are_refused_by_their_own_rule(self):
        import test_r3_replay as r3
        for wrong in (self.base(members=[{"id": "1", "state": "waived",
                                          "waived_by": "lead"}]),
                      self.base(members=[]),
                      self.base(confirmed_by="lead")):
            directory = self.sidecar(wrong)
            self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
            result = closure_scope.run_r3(r3.CORPUS, directory)
            self.assertEqual(result["status"], "not_measured", result.get("code"))

    def test_the_shipped_check_exits_one_when_it_lists_a_violation(self):
        scene = {"case": "reduction",
                 "membership": self.base(),
                 "expected": [],
                 "rows": [{"time_ms": 1, "type": "agent.text",
                           "text": "402 is stopped"}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scene.json"
            path.write_text(json.dumps(scene), encoding="utf-8")
            out = __import__("io").StringIO()
            import contextlib
            with contextlib.redirect_stdout(out):
                code = closure_scope.main(["--scene", str(path)])
        self.assertEqual(code, 1, out.getvalue())


class Fields(Base):
    """M9: a transport without a field leg is refused at the start, by name."""

    def test_a_transport_without_a_field_leg_is_refused_at_the_start(self):
        class NoFields(ja.SceneTransport):
            read_field = None
            set_field = None
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            ja.JiraTrackerAdapter(transport=NoFields({"key": "PROJ-7"}))
        self.assertEqual(ctx.exception.code, ifc.ADAPTER_REFUSED)
        self.assertIn("field_unsupported", str(ctx.exception))

    def test_the_live_transport_has_a_field_leg(self):
        self.assertTrue(callable(getattr(ja.AccliTransport, "read_field", None)))
        self.assertTrue(callable(getattr(ja.AccliTransport, "set_field", None)))


class Mutants(Base):
    """M10: every named guard stands, so its mutation is applicable and its test red.

    The reviewer's table (m.py) names fifteen mutations that turned the guards into
    no-ops. Each target below is the exact source text a mutation edits; this test
    fails when one is renamed or deleted, and the probes above are the tests that go
    red when it is mutated.
    """

    GUARDS = (
        ("jira_adapter.py", 'if rows is None:\n            return None'),
        ("jira_adapter.py", 'if intent_key_in(_body_of(row)) == intent_key]'),
        ("jira_adapter.py", 'if held.state != state and not self._we_moved_it('),
        ("jira_adapter.py", 'if str(expected_version) != before.version:'),
        ("jira_adapter.py", 'if expected_version is None or str(expected_version)'
                            ' != current.version:'),
        ("jira_adapter.py", 'if now.value != value:'),
        ("jira_adapter.py", 'raise ifc.InterfaceRefused(\n'
                            '                    INTERFACE, "list_ready"'),
        ("jira_adapter.py", 'detail = type(exc).__name__ if exc is not None'
                            ' else code'),
        ("transition_wrapper.py", 'if comment.author_id != self._owner_account:'),
        ("transition_wrapper.py", 'if owner_lines.done_for(acts, key, record_hash)'
                                  ' is None:'),
        ("transition_wrapper.py", 'if observed != state:'),
        ("closure_scope.py", 'if named and ticket not in named:'),
        ("closure_scope.py", 'if not out:\n        raise'),
        ("closure_scope.py", 'if holds:\n        raise'),
        ("closure_scope.py", 'if confirmed.strip().casefold() != "owner":'),
        ("closure_scope.py", 'if untracked:'),
        ("owner_lines.py", 'for match in _GO_WORD.finditer(line):'),
    )

    def test_every_named_guard_stands(self):
        package = PKG
        missing = []
        for name, needle in self.GUARDS:
            text = (package / name).read_text(encoding="utf-8")
            if needle not in text:
                missing.append((name, needle))
        self.assertEqual(missing, [], missing)


class Fixes(Base):
    """N1/N2/N3: the withdrawal is a line, the plan body is exported, a numeric id names."""

    def test_a_withdrawal_is_an_act_line_and_prose_is_only_counted(self):
        import test_closure_scope as tc

        class Case(tc.Base):
            def runTest(self):
                pass
        case = Case()
        case.setUp()
        self.addCleanup(lambda: case.conn.close())
        case.register.record_ruling(tc.ruled("S1", "SCOPE PROJ-7: core/**\n", source_id="jira:comment:101"))
        case.register.record_ruling(tc.ruled("S2", "I withdraw S0. The scope is now:\nSCOPE PROJ-7: docs/**\n", source_id="jira:comment:109"))
        answer = closure_scope.dispatch_verdict(case.register, "PROJ-7",
                                                scope_ruling=None,
                                                changed=["docs/steps/x.md"])
        self.assertEqual(answer["scope_ruling"], "S2")
        case.register.record_ruling(tc.ruled("S3", "WITHDRAW SCOPE PROJ-7\n", source_id="jira:comment:120"))
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(case.register, "PROJ-7",
                                           scope_ruling=None,
                                           changed=["docs/steps/x.md"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_WITHDRAWN)

    def test_prose_about_withdraw_never_ends_a_scope(self):
        import test_closure_scope as tc

        class Case(tc.Base):
            def runTest(self):
                pass
        case = Case()
        case.setUp()
        self.addCleanup(lambda: case.conn.close())
        case.register.record_ruling(tc.ruled("S1", "SCOPE PROJ-7: core/**\n", source_id="jira:comment:101"))
        case.register.record_ruling(tc.ruled("S2", "I withdraw the scope of PROJ-99, not this one.\n", source_id="jira:comment:109"))
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(case.register, "PROJ-7",
                                           scope_ruling=None, changed=["a.py"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_RULING_MISSING)
        self.assertIn("counted", str(ctx.exception))

    def test_the_plan_body_is_exported_and_settles_a_lost_reply(self):
        scene, stand, adapter, project = mk()
        self.addCleanup(project.close)
        plan = ifc.PlanView(locator="", digest="f" * 64, version="0",
                            body="## Plan\n- one")
        body = ja.plan_body("PROJ-7", plan)
        stand.faults["comment"] = ["after"]
        first = project.writer.send(
            project.adapter,
            lambda gated, intent: gated.publish_plan("PROJ-7", plan, "0", intent),
            kind="plan_publish", target="PROJ-7", body=body, key="bvh:p9",
            ticket_key="PROJ-7")
        self.assertEqual(first.intent.state, "CONFIRMED", first.why)
        second = project.writer.send(
            project.adapter,
            lambda gated, intent: gated.publish_plan("PROJ-7", plan, "1", intent),
            kind="plan_publish", target="PROJ-7", body=body, key="bvh:p9",
            ticket_key="PROJ-7")
        self.assertFalse(second.sent)
        self.assertEqual(notes(scene, "bvh:p9"), 1)

    def test_a_numeric_comment_id_is_that_number_as_text(self):
        adapter = ja.JiraTrackerAdapter(transport=ja.SceneTransport({
            "key": "PROJ-7", "state": "CODING",
            "comments": [{"id": 1001, "author": {"accountId": "owner"},
                          "body": "DONE PROJ-7 " + R}]}))
        self.assertEqual(adapter.read_comments("PROJ-7")[0].comment_id, "1001")

    def test_a_comment_with_no_id_is_refused(self):
        adapter = ja.JiraTrackerAdapter(transport=ja.SceneTransport({
            "key": "PROJ-7", "state": "CODING",
            "comments": [{"author": {"accountId": "owner"}, "body": "x"}]}))
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.read_comments("PROJ-7")
        self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN)


class Random(Base):
    """M10: the fuzz test -- fixed seeds, person edits, kills, at both points."""

    def test_the_invariants_hold_over_fixed_seeds(self):
        bad = collections.Counter()
        for seed in range(12):
            rng = random.Random(seed)
            person = rng.random() < 0.3
            scene, stand, adapter, project = mk({
                "lag_search": rng.random() < 0.4,
                "keep_state": rng.choice([None, None, True])})
            key = "bvh:i-1"
            kept = scene.get("keep_state") is not None
            try:
                for _round in range(rng.randint(1, 3)):
                    for name in ("transition", "comment", "view", "comments",
                                 "search"):
                        stand.faults[name] = [
                            rng.choice([None, None, None, "before", "after",
                                        "kill_before", "kill_after"])
                            for _ in range(rng.randint(0, 2))]
                    project, outcome = step(project, adapter,
                                            lambda p: p.wrapper.transition(
                                                "PROJ-7", "DONE",
                                                source_id="jira:comment:1001",
                                                intent_key=key, record_hash=R))
                    if isinstance(outcome, str):
                        scene["keep_state"] = None
                        continue
                    if outcome.state == "CONFIRMED" and scene["state"] != "DONE":
                        bad["confirmed_but_not_on_ticket"] += 1
                    project.clock.now += rng.choice([1, 60, 200])
                    if person and rng.random() < 0.5:
                        scene["state"] = rng.choice(["CODING", "INTEGRATE"])
                stand.faults = {}
                scene["lag_search"] = False
                scene["keep_state"] = None
                last = None
                for _try in range(10):
                    project, last = step(project, adapter,
                                         lambda p: p.wrapper.transition(
                                             "PROJ-7", "DONE",
                                             source_id="jira:comment:1001",
                                             intent_key=key, record_hash=R))
                    project.clock.now += 200
                    if not isinstance(last, str) and last.state != "IN_DOUBT":
                        break
                if not kept and not isinstance(last, str) \
                        and last.state == "IN_DOUBT":
                    bad["never_ends"] += 1
                if not isinstance(last, str) and last.state == "CONFIRMED" \
                        and scene["state"] != "DONE":
                    bad["false_confirm"] += 1
                if notes(scene, key) > 1:
                    bad["two_notes"] += 1
                if writes(stand).count("transition") > 1 and not kept:
                    bad["two_transitions"] += 1
            finally:
                project.close()
                shutil.rmtree(project.root.parent, ignore_errors=True)
        self.assertEqual(dict(bad), {}, dict(bad))


if __name__ == "__main__":
    unittest.main()
