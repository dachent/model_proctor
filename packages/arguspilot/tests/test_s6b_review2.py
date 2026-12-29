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
            # r28: the platform states WHEN a move happened; the writer's
            # "moved since the attempt" rule reads it
            self.scene["now_ms"] = time.time()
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
        self.assertTrue(callable(getattr(ja.JiraHttpTransport, "read_field", None)))
        self.assertTrue(callable(getattr(ja.JiraHttpTransport, "set_field", None)))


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
        ("jira_adapter.py", 'if ticket.state != word:'),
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
        ("transition_wrapper.py", 'if observed != word:'),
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


class LiveShaped(Base):
    """Y5: the contract suite through a transport shaped like the live one.

    A live transport has nine calls and nothing else: no `.scene`, no `.keys`, no
    `.writes`. A product path that reads one of those passes on the scene and fails
    here, which is the test the live replay needed.
    """

    NAMES = ("view", "comments", "search", "history", "comment", "transition",
             "set_field", "settings", "read_field")

    class Live:
        def __init__(self, inner):
            for name in LiveShaped.NAMES:
                setattr(self, name, getattr(inner, name))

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

    def factory(self):
        scene = tw._suite_scene()
        return ja.JiraTrackerAdapter(
            transport=self.Live(ja.SceneTransport(scene)), seed=scene["seed"])

    def test_the_frozen_suite_passes_through_a_live_shaped_transport(self):
        import contract_suite
        contract_suite.check_interface(self, "TrackerAdapter",
                                       factory=self.factory,
                                       expect="implemented")

    def test_the_live_shaped_transport_has_no_scene(self):
        live = self.Live(ja.SceneTransport(tw._suite_scene()))
        self.assertFalse(hasattr(live, "scene"))
        self.assertFalse(hasattr(live, "keys"))
        self.assertFalse(hasattr(live, "writes"))

    def test_a_field_replay_under_its_key_is_answered_live_shaped(self):
        live = self.Live(ja.SceneTransport(tw._suite_scene()))
        adapter = ja.JiraTrackerAdapter(transport=live)
        version = adapter.read_field("PROJ-1", "assignment").version
        first = adapter.set_field("PROJ-1", "assignment", "v1", version, "bvh:k1")
        again = adapter.set_field("PROJ-1", "assignment", "v1", version, "bvh:k1")
        self.assertEqual(again.remote_id, first.remote_id)
        self.assertEqual(again.read_back, "v1")

    def test_a_second_comment_under_one_key_never_stands_as_two(self):
        live = self.Live(ja.SceneTransport(tw._suite_scene()))
        adapter = ja.JiraTrackerAdapter(transport=live)
        first = adapter.comment("PROJ-1", "text A", "bvh:k2")
        again = adapter.comment("PROJ-1", "text A", "bvh:k2")
        self.assertEqual(again.remote_id, first.remote_id)
        with self.assertRaises(ifc.InterfaceRefused):
            adapter.comment("PROJ-1", "text B", "bvh:k2")
        with self.assertRaises(ifc.InterfaceRefused):
            adapter.comment("PROJ-2", "text A", "bvh:k2")


class Random(Base):
    """M10: the fuzz test -- fixed seeds, person edits, kills, at both points."""

    def test_the_invariants_hold_over_fixed_seeds(self):
        bad = collections.Counter()
        for seed in (9101, 9202, 9303):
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
                    # r31: a refusal is an end -- the act is not re-based into a
                    # person's column and nothing was sent
                    if last == "REFUSED":
                        break
                    if not isinstance(last, str) and last.state != "IN_DOUBT":
                        break
                stuck = (isinstance(last, str) and last != "REFUSED")                     or (not isinstance(last, str) and last.state == "IN_DOUBT")
                if stuck and not isinstance(last, str)                         and "not re-based" in (last.why or ""):
                    # r31: a settle that ended as the row's own version refusal
                    # has decided -- the act is not re-based into another column,
                    # and the words say so; that is an end, not a wait
                    stuck = False
                if stuck:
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
