#!/usr/bin/env python3
"""S4-O25: the scope brake and the rulings a ticket rests on (J-4, J-5).

J-4: an empty path list is no scope and is refused by name; a wildcard does not
reach verification-affecting files, workflows or frozen files unless the scope
names the file literally; and a ticket with no owner scope ruling is a refusal
at the bar, never "not judged".

J-5: a conflict on a ruling holds every ticket that rests on it -- the G0 pin's
rulings and `owner_rule` rows too -- and a watched ticket's SCOPE is read even
when it has no open item; a SCOPE line on an open Done ask never answers it.

Run: python -m unittest test_s4_o25_scope -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_bar_b  # noqa: E402
from gov_kit import GovCase, PROJECT, TARGET  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"


class Channel(GovCase):
    def project(self, **over):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        body.update(over)
        return body

    def build(self, **over):
        if not hasattr(self, "_gov") or self._gov is None:
            over.setdefault("project", self.project())
            self._gov = GovCase.governor(self, **over)
            self._gov._raw_tracker.author = MINE
        return self._gov

    @property
    def governor(self):
        return self.build()

    @property
    def register(self):
        return self.governor.register()

    def comment(self, body, comment_id="5001", author=OWNER, ticket=TICKET,
                at="2026-12-26T00:00:00"):
        self.governor._raw_tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), author, at, body=body, key=ticket))
        return "jira:comment:%s" % (comment_id,)

    def own_page(self):
        self.register.place_hold("PROJ-1", "wait for the owner",
                                 "jira:comment:500",
                                 [ifc.HoldPredicate("at_green", at_id="AT-1")])
        self.register.place_hold("ticket:PROJ-2", "another wait",
                                 "jira:comment:501",
                                 [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def page_elsewhere(self):
        self.register.place_hold("ticket:PROJ-2", "another wait",
                                 "jira:comment:501",
                                 [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def scope_texts(self, governor):
        conn = governor.store().connection()
        return [row["text"] for row in conn.execute(
            "SELECT text FROM rulings WHERE kind='scope' ORDER BY rowid")]

    def hold_states(self, governor, scope="PROJ-1"):
        return [one.state for one in self.register.holds(scope=scope)]

    def started(self, report):
        return [one.get("target") for one in report.dispatch.get("started") or ()]

    def decision(self, report, key="t-1"):
        for state in ("refused", "no_start", "started", "ready", "running"):
            for one in report.dispatch.get(state) or ():
                if one.get("target") == key:
                    return state, one
        return None, {}

    def relay(self, relay_id, session, seq, text, ruling):
        return self.register.record_relay(ifc.Relay(
            relay_id=relay_id, session_id=session, session_name=session,
            seq=seq, ruling_claimed=ruling, text=text, text_hash=""))


class EmptyScope(Channel):
    """J-4: an empty path list is no scope, refused by name."""

    def test_an_empty_scope_is_refused_and_releases_nothing(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment("SCOPE PROJ-1: , ,", "5001")
        report = self.tick(governor)
        self.assertEqual(self.scope_texts(governor), [],
                         "an empty scope was written as a ruling")
        self.assertEqual(self.hold_states(governor), ["held"],
                         "an empty scope released the hold")
        refused = [one for one in report.owner.get("refused") or ()
                   if one.get("comment_id") == "5001"]
        self.assertTrue(refused, report.owner.get("refused"))
        self.assertEqual(refused[0].get("code"), "request_invalid", refused[0])


class Resting(Channel):
    """J-5: a conflict on a ruling the ticket rests on holds it."""

    def test_a_conflict_on_an_owner_rule_that_names_the_ticket_holds_it(self):
        governor = self.build()
        self.page_elsewhere()
        self.register.record_ruling(ifc.Ruling(
            ruling_id="D-1", kind="owner_rule",
            text="the owner's rule for PROJ-1", text_hash="",
            source_id="jira:comment:1001", author_kind="owner"))
        self.relay("relay-a", "s-a", 1, "one side", "D-1")
        self.relay("relay-b", "s-b", 1, "another side", "D-1")
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertIn("D-1", one.get("detail") or "", one)
        self.assertEqual(self.started(report), [], report.dispatch["started"])

    def test_a_conflict_on_a_pinned_g0_ruling_holds_the_work(self):
        governor = self.build()
        self.page_elsewhere()
        conn = governor.store().connection()
        conn.execute(
            "INSERT INTO g0_manifest(id, repo, ref, sha, pusher, scope_count, "
            "ruling_count, imported_at) VALUES(?,?,?,?,?,?,?,?)",
            ("g0-test", "example/assignment", "main", "a" * 40, None, 1, 1,
             "2026-12-20T00:00:00"))
        governor.store().append(conn, ifc.Event(
            event_id="manifest:g0-test:import:1", kind="import",
            entity_type="manifest", entity_id="g0-test",
            at="2026-12-20T00:00:00",
            payload={"scopes": {"S2": "0" * 64},
                     "ruling_hashes": {"D-1": "1" * 64}}), 0)
        conn.commit()
        self.relay("relay-a", "s-a", 1, "one side", "D-1")
        self.relay("relay-b", "s-b", 1, "another side", "D-1")
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertEqual(self.started(report), [], report.dispatch["started"])

    def test_a_watched_ticket_with_no_item_is_read_for_scope(self):
        target = dict(TARGET, tracker_ticket="PROJ-3",
                      selection={"keys": ["PROJ-3"]})
        governor = self.build(targets=[target],
                              project=self.project(selection={
                                  "keys": ["PROJ-3"]}))
        self.own_page()
        self.tick(governor)                    # the holds' pages
        self.comment("SCOPE PROJ-3: core/**", "6001", ticket="PROJ-3")
        report = self.tick(governor)
        self.assertIn("SCOPE PROJ-3: core/**", self.scope_texts(governor),
                      report.owner)
        import closure_scope
        newest = closure_scope.newest_scope_ruling(self.register, "PROJ-3")
        self.assertEqual(newest["text"], "SCOPE PROJ-3: core/**")

    def test_a_scope_line_on_an_open_ask_never_answers_it(self):
        governor = self.build()
        conn = governor.store().connection()
        store = governor.store()
        thread = governor._raw_tracker.comments.setdefault(TICKET, [])
        thread.append(ifc.Comment("8001", MINE, "2026-12-26T00:00:00",
                                  body="the question", key=TICKET))
        store.append(conn, ifc.Event(
            event_id="page:test:8001", kind="page", entity_type="page",
            entity_id="test:8001", at="2026-12-26T00:00:00",
            payload={"ticket": TICKET, "comment_id": "8001"}), 0)
        store.append(conn, ifc.Event(
            event_id="done_ask_gate:%s:%s:1" % (TICKET, "d" * 12),
            kind="decision", entity_type="done_ask_gate", entity_id=TICKET,
            at="2026-12-26T00:00:00",
            payload={"state": "open", "ticket": TICKET,
                     "record_hash": "d" * 64, "occurrence": 1,
                     "question": "q-1", "comment_id": "8001",
                     "asked_by": "DoneGate.ask",
                     "at": "2026-12-26T00:00:00"}), 0)
        conn.commit()
        self.comment("SCOPE PROJ-1: core/**", "8002")
        report = self.tick(governor)
        self.assertIn("SCOPE PROJ-1: core/**", self.scope_texts(governor),
                      report.owner)
        import owner_channel
        self.assertIn("ask:q-1", [one["id"] for one in
                                  owner_channel.ask_items(governor)],
                      "a SCOPE line answered the Done ask")


class Bar(test_bar_b.Base):
    """J-4: the bar's scope rule on the real hook over the real store."""

    def project(self, keys=("DEMO-1",)):
        import project_config
        body = json.loads(json.dumps(test_bar_b.TierRules.CONFIG))
        body["selection"] = {"keys": list(keys)}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
        project_config.load(str(path))
        return str(path)

    def ruling(self, text="SCOPE DEMO-1: docs/**",
               source="github:comment:12", ruling_id="R-scope-1"):
        import ledger
        self.bed.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (ruling_id, "scope", text, ledger.text_hash(text), source, "owner",
             1, "2026-12-24T10:00:00"))
        self.bed.conn.commit()

    def host(self, changed):
        host = test_bar_b.PipelineHost(
            [test_bar_b.real.Pr(1, test_bar_b.HEAD)],
            {test_bar_b.HEAD: (test_bar_b.a_green_run(),)},
            settings={"integration/s2": test_bar_b.SPRINT_SETTINGS,
                      "main": test_bar_b.MAIN_SETTINGS})
        host.trees[test_bar_b.HEAD] = "tree-head"
        host.changed = tuple(changed)
        host.check["message"] = ("a change\nTier: T1\nData: repo_code\n"
                                 "Undo: <=2\n\nDEMO-1")
        return host

    def tick_scope(self, changed):
        self.bed.receipt("tree-head")
        self.scope_host = self.host(changed)
        return self.tick(self.scope_host, project=self.project())

    def test_a_double_star_does_not_reach_a_verification_file(self):
        self.ruling("SCOPE DEMO-1: **")
        one = self.answer(self.tick_scope(("conftest.py",)))
        self.assertIn("scope_outside", one["codes"], one)
        self.assertFalse(one["approved"], one)

    def test_a_double_star_does_not_reach_a_workflow_or_a_frozen_file(self):
        self.ruling("SCOPE DEMO-1: **")
        one = self.answer(self.tick_scope(
            (".github/workflows/ci.yml", "core/state_schema.py")))
        self.assertIn("scope_outside", one["codes"], one)
        self.assertFalse(one["approved"], one)

    def test_a_scope_that_names_the_file_literally_reaches_it(self):
        self.ruling("SCOPE DEMO-1: conftest.py, docs/**")
        one = self.answer(self.tick_scope(("conftest.py",)))
        self.assertNotIn("scope_outside", one["codes"], one)
        self.assertEqual((one.get("scope") or {}).get("scope"),
                         ["conftest.py", "docs/**"], one)

    def test_a_ticket_with_no_scope_ruling_is_refused_by_name(self):
        one = self.answer(self.tick_scope(("docs/notes.md",)))
        self.assertIn("scope_ruling_missing", one["codes"], one)
        self.assertFalse(one["approved"], one)


if __name__ == "__main__":
    unittest.main()
