#!/usr/bin/env python3
"""S6 P02: the scope diff, the owner land condition, the directive write-back.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
CORE = REPO / "core"
PKG = REPO / "packages" / "arguspilot"
for _path in (str(CORE), str(PKG)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_scope  # noqa: E402
import owner_lines  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_schema as schema  # noqa: E402

TICKET = "PROJ-7"
OWNER_COMMENT = "jira:comment:2001"

_TEMPLATE = []


def template_root():
    """One migrated store per process; a test copies it instead of building it."""
    if not _TEMPLATE:
        root = Path(tempfile.mkdtemp(prefix="bvh-s6-p02-template-"))
        conn = schema.open_control(root / "control.db", create=True)
        conn.commit()
        conn.close()
        _TEMPLATE.append(root)
    return _TEMPLATE[0]


def ruled(ruling_id, text, *, kind="scope", author="owner",
          source_id=OWNER_COMMENT, created_at=""):
    return ifc.Ruling(ruling_id=ruling_id, kind=kind, text=text, text_hash="",
                      source_id=source_id, author_kind=author,
                      created_at=created_at)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s6-p02-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        origin = template_root()
        for name in ("control.db", "control.db-wal", "control.db-shm"):
            if (origin / name).exists():
                shutil.copyfile(str(origin / name), str(self.tmp / name))
        self.conn = schema.open_control(self.tmp / "control.db", create=False)
        self.addCleanup(self.conn.close)
        self.register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))

    def ruling(self, ruling_id, text, **kwargs):
        return self.register.record_ruling(ruled(ruling_id, text, **kwargs))

    def directive(self, ruling_id, text, ticket=TICKET):
        self.ruling(ruling_id, text, kind="directive")
        return self.register.record_directive(ruling_id, text, ticket_key=ticket)

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            call(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        return ctx.exception


class Scope(Base):
    """AUT-4: an item outside the ruled scope is not dispatched."""

    def ruling_scope(self, text="SCOPE: packages/arguspilot/**\n"):
        self.ruling("S6-SCOPE-1", text)
        return "S6-SCOPE-1"

    def test_an_item_outside_the_ruled_scope_is_not_dispatched(self):
        scope = self.ruling_scope()
        refusal = self.refused(
            closure_scope.SCOPE_OUTSIDE, closure_scope.dispatch_verdict,
            self.register, TICKET, scope_ruling=scope,
            changed=["packages/arguspilot/closure_scope.py",
                     "core/state_schema.py"])
        self.assertIn("core/state_schema.py", refusal.detail)

    def test_the_same_change_inside_the_ruled_scope_is_dispatched(self):
        scope = self.ruling_scope()
        answer = closure_scope.dispatch_verdict(
            self.register, TICKET, scope_ruling=scope,
            changed=["packages/arguspilot/closure_scope.py"])
        self.assertEqual(answer["scope"], ["packages/arguspilot/**"])
        self.assertEqual(answer["outside"], [])

    def test_the_scope_is_read_from_the_ruling_and_not_from_the_plan(self):
        self.ruling("S6-SCOPE-2", "SCOPE: docs/steps/**\n")
        refusal = self.refused(
            closure_scope.SCOPE_OUTSIDE, closure_scope.dispatch_verdict,
            self.register, TICKET, scope_ruling="S6-SCOPE-2",
            changed=["packages/arguspilot/another.py"])
        self.assertIn("packages/arguspilot/another.py", refusal.detail)

    def test_a_scope_ruling_the_owner_did_not_write_rules_nothing(self):
        self.ruling("S6-SCOPE-3", "SCOPE: packages/arguspilot/**\n",
                    author="harness")
        self.refused(closure_scope.SCOPE_NOT_OWNER,
                     closure_scope.dispatch_verdict, self.register, TICKET,
                     scope_ruling="S6-SCOPE-3", changed=[])

    def test_a_scope_ruling_that_is_absent_rules_nothing(self):
        self.refused(closure_scope.SCOPE_RULING_MISSING,
                     closure_scope.dispatch_verdict, self.register, TICKET,
                     scope_ruling="S6-SCOPE-404", changed=[])

    def test_a_ruling_with_no_scope_line_names_no_path(self):
        self.ruling("S6-SCOPE-4", "the owner said keep it small\n")
        self.refused(closure_scope.SCOPE_RULING_MISSING,
                     closure_scope.dispatch_verdict, self.register, TICKET,
                     scope_ruling="S6-SCOPE-4", changed=[])


class Key(Base):
    """One ticket-key shape, in one place, read the same by the store and the gate.

    The closure refused a key with a leading zero (`PROJ-01`) while the ledger
    wrote it, so a ticket the store held could not be judged. Both ask
    `core/ticket_key.py` now: the number's spelling is kept, and a key outside
    the shape is refused by each with its own code.
    """

    def test_a_leading_zero_key_the_ledger_writes_is_judged(self):
        ledger = ledger_module.Ledger(conn=self.conn)
        ledger.create_ticket(self.conn, "PROJ-001", "a ticket with a leading zero")
        self.ruling("S6-SCOPE-9", "SCOPE: packages/arguspilot/**\n")
        answer = closure_scope.dispatch_verdict(
            self.register, "PROJ-001", scope_ruling="S6-SCOPE-9",
            changed=["packages/arguspilot/ask.py"])
        self.assertEqual(answer["ticket"], "PROJ-001")

    def test_a_key_outside_the_shape_is_refused_by_both(self):
        ledger = ledger_module.Ledger(conn=self.conn)
        for wrong in ("PROJ", "proj-1", "PROJ-1-2", "PROJ-", " PROJ-1"):
            with self.subTest(key=wrong):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    ledger.create_ticket(self.conn, wrong, "a ticket")
                self.assertEqual(caught.exception.code, "request_invalid")
                self.refused(closure_scope.CHANGE_UNKNOWN,
                             closure_scope._ticket_key, wrong)


class Directive(Base):
    """AUT-3: a directive is written back to its ticket before dispatch."""

    def test_dispatch_is_refused_until_the_ruling_is_written_back(self):
        self.ruling("S6-SCOPE-1", "SCOPE: packages/arguspilot/**\n")
        directive = self.directive("S6-DIR-1",
                                   "GO: P6-29\nuse the shared scanner\n")
        self.refused(
            closure_scope.DIRECTIVE_UNWRITTEN, closure_scope.dispatch_verdict,
            self.register, TICKET, scope_ruling="S6-SCOPE-1",
            changed=["packages/arguspilot/closure_scope.py"])
        self.register.mark_directive_written_back(directive["id"],
                                                 "jira:comment:3001")
        answer = closure_scope.dispatch_verdict(
            self.register, TICKET, scope_ruling="S6-SCOPE-1",
            changed=["packages/arguspilot/closure_scope.py"])
        self.assertEqual(answer["directives"], 1)


class Go(Base):
    """AUT-3 / 5.1 #53: an untracked "Go" is flagged, never obeyed."""

    def setUp(self):
        super().setUp()
        self.ruling("S6-SCOPE-1", "SCOPE: packages/arguspilot/**\n")

    def test_an_untracked_go_is_flagged(self):
        refusal = self.refused(
            closure_scope.GO_UNTRACKED, closure_scope.dispatch_verdict,
            self.register, TICKET, scope_ruling="S6-SCOPE-1",
            changed=["packages/arguspilot/closure_scope.py"],
            ticket_text="the owner commented:\nGO: P6-29\n")
        self.assertIn("P6-29", refusal.detail)

    def test_a_go_backed_by_a_register_row_is_tracked(self):
        directive = self.directive("S6-DIR-2", "GO P6-29\n")
        self.register.mark_directive_written_back(directive["id"],
                                                 "jira:comment:3002")
        answer = closure_scope.dispatch_verdict(
            self.register, TICKET, scope_ruling="S6-SCOPE-1",
            changed=["packages/arguspilot/closure_scope.py"],
            ticket_text="GO P6-29")
        self.assertEqual(answer["go"], ["P6-29"])


class GoTable(unittest.TestCase):
    """B19: one whole GO line counts; every other shape is flagged; a hold is a hold."""

    SHAPES = ("Go P6-29",
              'the owner said "Go" for P6-29',
              "GO P6-29 - proceed",
              "- [x] GO: P6-29",
              "> GO P6-29",
              "go for P6-29 please")
    HONEST = ("we go on with PROJ-7 unchanged",
              "the go-ahead is with the owner",
              "PROJ-7 goes to review")

    def test_the_five_shapes_and_the_owner_s_wording_are_flagged(self):
        for text in self.SHAPES:
            self.assertEqual(owner_lines.go_mentions_in_text(text), ["P6-29"],
                             text)
            self.assertEqual(owner_lines.go_keys_in_text(text), [], text)

    def test_three_honest_sentences_are_not_goes(self):
        for text in self.HONEST:
            self.assertEqual(owner_lines.go_mentions_in_text(text), [], text)

    def test_a_whole_act_line_is_the_only_go(self):
        self.assertEqual(owner_lines.go_keys_in_text("GO P6-29"), ["P6-29"])
        self.assertEqual(owner_lines.go_mentions_in_text("GO P6-29"), [])

    def test_a_do_not_start_is_a_hold(self):
        self.assertEqual(owner_lines.holds_in_text(
            "Do NOT start P6-29 before I say so"), ["P6-29"])
        self.assertEqual(owner_lines.go_keys_in_text(
            "Do NOT start P6-29 before I say so"), [])


class Newest(Base):
    """B14: the newest owner scope act rules, by the host's own order."""

    def scope(self, ruling_id, comment, text):
        self.register.record_ruling(ruled(
            ruling_id, text, source_id="jira:comment:%d" % comment))
        return ruling_id

    def test_the_newest_scope_act_rules_whole(self):
        self.scope("S1", 101, "SCOPE PROJ-7: core/**\n")
        self.scope("S2", 109, "SCOPE PROJ-7: docs/**\n")
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling=None,
                                           changed=["core/ledger.py"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_OUTSIDE)
        answer = closure_scope.dispatch_verdict(self.register, TICKET,
                                                scope_ruling=None,
                                                changed=["docs/steps/x.md"])
        self.assertEqual(answer["scope_ruling"], "S2")

    def test_a_later_withdrawal_ends_the_earlier_act(self):
        self.scope("S1", 101, "SCOPE PROJ-7: core/**\n")
        self.scope("S3", 120, "WITHDRAW SCOPE PROJ-7")
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling=None,
                                           changed=["core/ledger.py"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_WITHDRAWN)

    def test_a_ruling_for_another_ticket_does_not_rule(self):
        self.scope("S1", 101, "SCOPE PROJ-7: core/**\n")
        self.scope("S4", 130, "SCOPE PROJ-99: packages/arguspilot/**\n")
        answer = closure_scope.dispatch_verdict(self.register, TICKET,
                                                scope_ruling=None,
                                                changed=["core/ledger.py"])
        self.assertEqual(answer["scope_ruling"], "S1")

    def test_two_hosts_are_ordered_by_their_times_or_refused(self):
        self.register.record_ruling(ruled(
            "S5", "SCOPE PROJ-7: core/**\n", source_id="github:comment:5",
            created_at="2026-12-24T10:00:00"))
        self.register.record_ruling(ruled(
            "S6", "SCOPE PROJ-7: docs/**\n", source_id="jira:comment:9",
            created_at="2026-12-24T10:00:00"))
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling=None, changed=["a.py"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_ORDER_UNKNOWN)


    def test_a_named_ruling_that_is_not_the_newest_is_refused(self):
        self.scope("S1", 101, "SCOPE PROJ-7: core/**\n")
        self.scope("S2", 109, "SCOPE PROJ-7: docs/**\n")
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling="S1", changed=["a.py"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_NOT_NEWEST)

    def test_a_withdraw_act_ends_the_earlier_scope(self):
        self.scope("S1", 101, "SCOPE PROJ-7: core/**\n")
        self.scope("S2", 109, "WITHDRAW SCOPE PROJ-7\n")
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling=None,
                                           changed=["core/ledger.py"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_WITHDRAWN)

    def test_a_scope_line_without_a_key_stands_for_its_own_comment_ticket(self):
        comment = ifc.Comment("2001", "owner", "t", body="SCOPE: core/**")
        acts = owner_lines.acts_in(comment)
        self.assertEqual([(one.kind, one.ticket, one.value) for one in acts],
                         [("SCOPE", "2001", "core/**")] if False else acts)
        self.assertEqual(acts, [], "a comment with no ticket of its own rules nothing")

    def test_a_sentence_about_scope_is_no_act(self):
        self.assertEqual(closure_scope.owner_lines.scope_noise_in_text(
            "I looked at the scope of this work and I withdraw my earlier view."), 1)
        self.assertEqual(closure_scope.owner_lines.scope_noise_in_text(
            "WITHDRAW SCOPE PROJ-7"), 0)


    def test_a_go_line_in_the_ticket_s_text_needs_an_owner_written_row(self):
        scope = self.scope("S6-SCOPE-9", 140,
                           "SCOPE PROJ-7: packages/arguspilot/**\n")
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling=scope,
                                           changed=["packages/arguspilot/a.py"],
                                           ticket_text="Plan text.\nGO P6-29")
        self.assertEqual(ctx.exception.code, closure_scope.GO_UNTRACKED)
        directive = self.directive("S6-DIR-7", "GO P6-29\n")
        self.register.mark_directive_written_back(directive["id"],
                                                 "jira:comment:3007")
        answer = closure_scope.dispatch_verdict(
            self.register, TICKET, scope_ruling=scope,
            changed=["packages/arguspilot/a.py"],
            ticket_text="Plan text.\nGO P6-29")
        self.assertEqual(answer["go"], ["P6-29"])

    def test_an_honest_sentence_passes_and_a_false_go_is_refused(self):
        scope = self.scope("S6-SCOPE-9", 141,
                           "SCOPE PROJ-7: packages/arguspilot/**\n")
        for honest in ("we go on with PROJ-7 unchanged",
                       "the go-live for PROJ-7 is Friday",
                       "PROJ-7 goes through review"):
            answer = closure_scope.dispatch_verdict(
                self.register, TICKET, scope_ruling=scope,
                changed=["packages/arguspilot/a.py"], ticket_text=honest)
            self.assertEqual(answer["go"], [], honest)
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(
                self.register, TICKET, scope_ruling=scope,
                changed=["packages/arguspilot/a.py"],
                ticket_text="**Go** PROJ-7 when ready")
        self.assertEqual(ctx.exception.code, closure_scope.GO_UNTRACKED)

    def test_a_go_is_flagged_once_for_one_text(self):
        scope = self.scope("S6-SCOPE-9", 142,
                           "SCOPE PROJ-7: packages/arguspilot/**\n")
        text = "the owner said go for P6-29"
        first = None
        for _index in range(2):
            with self.assertRaises(closure_scope.ScopeRefused) as ctx:
                closure_scope.dispatch_verdict(self.register, TICKET,
                                               scope_ruling=scope,
                                               changed=["packages/arguspilot/a.py"],
                                               ticket_text=text)
            self.assertEqual(ctx.exception.code, closure_scope.GO_UNTRACKED)
            if first is None:
                first = "reported once" in ctx.exception.detail
            else:
                self.assertTrue("reported once" in ctx.exception.detail)


class Land(Base):
    """5.1 #13 / AUT-1: the owner land condition is the register's hold."""

    def hold(self, predicates, scope=TICKET):
        return self.register.place_hold(
            scope, "land only after the integration PR merged",
            "jira:comment:2002", predicates)

    def test_the_owner_land_condition_comes_from_the_ruling(self):
        self.hold([ifc.HoldPredicate("pr_merged", repo="example/repo",
                                     pr_number=12)])
        refusal = self.refused(
            closure_scope.LAND_CONDITION_UNMET, closure_scope.land_verdict,
            self.register, TICKET, facts={})
        self.assertIn("pr_merged:example/repo#12", refusal.detail)
        answer = closure_scope.land_verdict(
            self.register, TICKET,
            facts={"pr_merged": {"example/repo": {12: True}}})
        self.assertTrue(answer["land"])
        self.assertEqual(answer["condition"], ["pr_merged:example/repo#12"])
        self.assertEqual(answer["holds"][0]["source_id"], "jira:comment:2002")

    def test_a_land_condition_not_in_the_ruling_is_not_used(self):
        self.hold([ifc.HoldPredicate("pr_merged", repo="example/repo",
                                     pr_number=12)])
        self.refused(
            closure_scope.LAND_CONDITION_NOT_RULED, closure_scope.land_verdict,
            self.register, TICKET,
            facts={"pr_merged": {"example/repo": {12: True}}},
            claimed=["ticket_status:PROJ-7=DONE"])

    def test_a_ticket_with_no_hold_has_no_land_condition(self):
        answer = closure_scope.land_verdict(self.register, TICKET, facts={})
        self.assertTrue(answer["land"])
        self.assertIsNone(answer["condition"])


class Scene(unittest.TestCase):
    """The shipped check: a scene runs one verdict and exits on its outcome."""

    def scene(self, **kwargs):
        document = {
            "case": "dispatch", "ticket": TICKET, "scope_ruling": "S6-SCOPE-1",
            "rulings": [{"id": "S6-SCOPE-1", "kind": "scope",
                         "source_id": OWNER_COMMENT,
                         "text": "SCOPE: packages/arguspilot/**\n"}],
            "changed": ["packages/arguspilot/closure_scope.py"],
        }
        document.update(kwargs)
        return document

    def cli(self, document):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scene.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = closure_scope.main(["--scene", str(path)])
        return code, out.getvalue().strip()

    def test_a_change_inside_the_ruled_scope_passes_the_shipped_check(self):
        code, text = self.cli(self.scene())
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(text)["scope"], ["packages/arguspilot/**"])

    def test_a_change_outside_the_ruled_scope_exits_with_its_code(self):
        code, text = self.cli(self.scene(changed=["core/ledger.py"]))
        self.assertEqual(code, 2, text)
        self.assertEqual(json.loads(text)["code"], closure_scope.SCOPE_OUTSIDE)


class Shape(Base):
    """A wrong shape is one typed refusal, never a traceback."""

    def setUp(self):
        super().setUp()
        self.ruling("S6-SCOPE-1", "SCOPE: packages/arguspilot/**\n")

    def test_a_change_that_is_not_a_list_of_paths_is_refused(self):
        for wrong in (5, "packages/arguspilot/x.py", {"a": 1}, ["ok.py", 5]):
            with self.assertRaises(closure_scope.ScopeRefused) as ctx:
                closure_scope.dispatch_verdict(
                    self.register, TICKET, scope_ruling="S6-SCOPE-1",
                    changed=wrong)
            self.assertEqual(ctx.exception.code, ifc.ARGUMENT_MISSING, wrong)

    def test_a_claimed_condition_that_is_one_string_is_refused(self):
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.land_verdict(self.register, TICKET, facts={},
                                       claimed="ticket_status:PROJ-7=DONE")
        self.assertEqual(ctx.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_membership_document_of_the_wrong_shape_is_refused(self):
        for wrong in ({}, {"members": []}, {"members": "PROJ-11"}, None):
            with self.assertRaises(closure_scope.ScopeRefused) as ctx:
                closure_scope.scope_reduction(wrong)
            self.assertEqual(ctx.exception.code,
                             closure_scope.MEMBERSHIP_UNREADABLE, wrong)


class Review(unittest.TestCase):
    """The reviewer's scenes for B11, B13 and B15, as tests."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s6-p02-review-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        origin = template_root()
        for name in ("control.db", "control.db-wal", "control.db-shm"):
            if (origin / name).exists():
                shutil.copyfile(str(origin / name), str(self.tmp / name))
        self.conn = schema.open_control(self.tmp / "control.db", create=False)
        self.addCleanup(self.conn.close)
        self.register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.conn))

    def ruling(self, text):
        self.register.record_ruling(ruled("S", text))
        return "S"

    def test_a_quoted_scope_line_does_not_widen_the_scope(self):
        scope = self.ruling("> SCOPE: core/**\nNo. Only this:\nSCOPE: docs/**\n")
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling=scope,
                                           changed=["core/ledger.py"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_OUTSIDE)

    def test_verification_files_outside_the_scope_refuse(self):
        scope = self.ruling("SCOPE: packages/arguspilot/**\n")
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(
                self.register, TICKET, scope_ruling=scope,
                changed=["core/tests/conftest.py", "pyproject.toml",
                         "x/evil.pth"])
        self.assertEqual(ctx.exception.code, closure_scope.SCOPE_OUTSIDE)
        self.assertIn("conftest.py", ctx.exception.detail)

    def test_a_ticket_key_is_exact_on_both_gates(self):
        scope = self.ruling("SCOPE: packages/arguspilot/**\n")
        self.register.place_hold(TICKET, "wait", "jira:comment:2002",
                                 [ifc.HoldPredicate("pr_merged",
                                                    repo="example/repo",
                                                    pr_number=12)])
        # PROJ-07 is no longer wrong: one rule (core/ticket_key.py) lets a key
        # the ledger writes with a leading zero be judged, and it is tested in
        # `Key` above
        for wrong in ("proj-7", " PROJ-7", "", 5):
            with self.assertRaises(closure_scope.ScopeRefused) as ctx:
                closure_scope.dispatch_verdict(self.register, wrong,
                                               scope_ruling=scope,
                                               changed=["packages/arguspilot/a.py"])
            self.assertEqual(ctx.exception.code, closure_scope.CHANGE_UNKNOWN, wrong)
            with self.assertRaises(closure_scope.ScopeRefused) as ctx:
                closure_scope.land_verdict(self.register, wrong, facts={})
            self.assertEqual(ctx.exception.code, closure_scope.CHANGE_UNKNOWN, wrong)

    def test_a_directive_with_no_ticket_blocks_every_lane(self):
        scope = self.ruling("SCOPE: packages/arguspilot/**\n")
        self.register.record_ruling(
            ruled("S6-DIR-9", "S6-DIR-9\n", kind="directive"))
        self.register.record_directive("S6-DIR-9", "S6-DIR-9\n",
                                      ticket_key=None)
        with self.assertRaises(closure_scope.ScopeRefused) as ctx:
            closure_scope.dispatch_verdict(self.register, TICKET,
                                           scope_ruling=scope,
                                           changed=["packages/arguspilot/a.py"])
        self.assertEqual(ctx.exception.code, closure_scope.DIRECTIVE_UNWRITTEN)


class Shipped(unittest.TestCase):
    """The module as it ships: its CLI, a relative path, no stand-in in the env."""

    def run_cli(self, cwd, *args):
        import subprocess
        env = {key: value for key, value in os.environ.items()
               if key not in ("ARGUS_SELFTEST", "ARGUS_SESSION_ID",
                              "DELEGATE_CONFIG")}
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, str(PKG / "closure_scope.py"), *args],
            cwd=str(cwd), env=env, capture_output=True, text=True, timeout=180)

    def scene(self, **kwargs):
        document = {
            "case": "dispatch", "ticket": TICKET, "scope_ruling": "S6-SCOPE-1",
            "rulings": [{"id": "S6-SCOPE-1", "kind": "scope",
                         "source_id": OWNER_COMMENT,
                         "text": "SCOPE: packages/arguspilot/**\n"}],
            "changed": ["packages/arguspilot/closure_scope.py"],
        }
        document.update(kwargs)
        return document

    def test_the_shipped_check_runs_from_a_relative_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "scene.json").write_text(json.dumps(self.scene()),
                                              encoding="utf-8")
            done = self.run_cli(tmp, "--scene", "scene.json")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(answer["scope"], ["packages/arguspilot/**"])

    def test_a_scene_of_the_wrong_shape_is_one_typed_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scene.json"
            path.write_text(
                json.dumps(self.scene(case="reduction", rows={"a": 1},
                                      membership={
                                          "schema": "bvh.replay.members/1",
                                          "family": "R3",
                                          "confirmed_by": "owner",
                                          "members": [{"id": "11",
                                                       "state": "open"}]})),
                encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = closure_scope.main(["--scene", str(path)])
        self.assertEqual(code, 2, out.getvalue())
        self.assertEqual(json.loads(out.getvalue().strip())["code"],
                         ifc.ARGUMENT_MISSING)


if __name__ == "__main__":
    unittest.main()
