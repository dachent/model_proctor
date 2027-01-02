#!/usr/bin/env python3
"""COU-4 through the shipped tick: the ticket's findings, listed, holding nothing.

`bar/approval.post_findings` had no caller, so an open council finding never
reached the pull request (lanes/s1/S4-callers.md, row A-01: `findings_check_posted:
false` on a green PR whose ticket carries one). The hook lists it here, for the
owner's merge decision and for nothing else:

  * a finding never withholds, grants or withdraws an approval (owner ruling);
  * one list per head and content -- a second tick posts nothing new;
  * a changed list is another object, and a closed finding leaves the list;
  * no open finding and nothing posted before: nothing is posted;
  * a store that cannot be read, and a post that failed, are named and tried
    again on the next tick, and neither stands in the approval's way.

Driven through `bar_hook.Hook.tick` over the bar's own doubles (`test_bar_b`).
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _support import PKG, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "bar"))

import interfaces as ifc  # noqa: E402
import suite  # noqa: E402
import test_bar_b  # noqa: E402
# the bar's own host module, named here because a base reached through a module
# attribute is followed through the module the reader names (count_tests)
import test_gov_bar_real as real  # noqa: E402

REPO = "org/name"


def _listed(host):
    """Every findings list this host was sent, as (`sha`, `summary`, `key`)."""
    import approval
    return [(row[0], row[3], row[4]) for row in host.listed
            if row[1] == approval.FINDINGS_CHECK]


class Writer(suite.Writer):
    """`suite.Writer` with the one read `post_findings` makes of the ledger.

    The real `RemoteWriter.intents(state)` answers the rows of ours the store
    confirms; this double answers the lists it confirmed itself, which is the
    same question for one write.
    """

    def __init__(self):
        super().__init__()
        self.confirmed = []

    def send(self, adapter, call, *, kind, target, body="", key=None, **rest):
        out = super().send(adapter, call, kind=kind, target=target, body=body,
                           key=key, **rest)
        outcome = str(getattr(getattr(out, "result", None), "outcome", "") or "")
        if outcome.upper() in ("CONFIRMED", "LANDED"):
            self.confirmed.append(key)
        return out

    def intents(self, state="CONFIRMED"):
        return [type("Row", (), {"key": key})() for key in self.confirmed]


class Listing(test_bar_b.PipelineHost):
    """The bar's host, with every check it is sent kept where it lands."""

    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self.listed = []
        self.down = False
        self.lose = False

    def post_check(self, sha, name, state, summary, intent_key):
        if self.down:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.ADAPTER_UNKNOWN, "the host is down")
        self.listed.append((sha, name, state, summary, intent_key))
        self.keys[intent_key] = ifc.Found(intent_key, name, "check")
        if self.lose:
            self.lose = False
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.ADAPTER_UNKNOWN, "the reply was lost")
        return ifc.Delivery("posted", key=intent_key, remote_id=name)


class Bed(test_bar_b.Base):
    """One ticket, its findings in the real store, and the bar's own host."""

    def setUp(self):
        super().setUp()
        self.owner_scope()

    def owner_scope(self, ticket="DEMO-1", paths="**",
                    source="github:comment:9001"):
        """S4-O25 (J-4): the owner's ruling the head's ticket now needs.

        The bar refuses a head whose ticket the register holds no owner scope
        ruling for (J-4, step/S4-O35); this fixture's store predates that rule
        and its head is judged against the owner's own scope.
        """
        import grant_register
        import ledger as ledger_module
        register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=self.bed.conn))
        register.record_ruling(ifc.Ruling(
            ruling_id="R-scope-1", kind="scope",
            text="SCOPE %s: %s" % (ticket, paths), text_hash="",
            source_id=source, author_kind="owner", verbatim=True,
            created_at="2026-12-24T10:00:00"))

    def project(self, keys=("DEMO-1",)):
        import json as _json
        import project_config
        body = _json.loads(_json.dumps(test_bar_b.TierRules.CONFIG))
        body["selection"] = {"keys": list(keys)}
        path = self.bed.roots.tmp / "project.json"
        path.write_text(_json.dumps(body), encoding="utf-8", newline="\n")
        project_config.load(str(path))
        return str(path)

    def host(self, changed=("docs/ONBOARDING.md",)):
        host = Listing([real.Pr(1, test_bar_b.HEAD)],
                       {test_bar_b.HEAD: (test_bar_b.a_green_run(),)},
                       settings={"integration/s2": test_bar_b.SPRINT_SETTINGS,
                                 "main": test_bar_b.MAIN_SETTINGS})
        host.trees[test_bar_b.HEAD] = "tree-head"
        host.changed = tuple(changed)
        host.check["message"] = ("a change\nTier: T1\nData: repo_code\n"
                                 "Undo: <=2\n\nDEMO-1")
        host.repo = REPO
        return host

    def store(self):
        import closure_store
        return closure_store.ClosureStore(self.bed.conn)

    def record(self, finding_id="F-COUNCIL-1", summary="a finding with no test",
               ticket="DEMO-1", source="council"):
        return self.store().record_finding(self.bed.conn, finding_id, ticket,
                                           source, summary)

    def close(self, finding_id="F-COUNCIL-1"):
        return self.store().close_finding(self.bed.conn, finding_id, "owner",
                                          "the case is a test now", 1)

    def corrupt(self):
        """A finding row in a state the store never wrote: a read that fails."""
        import ledger as ledger_module
        ledger_module.Ledger(conn=self.bed.conn).append(
            self.bed.conn, ifc.Event(
                event_id="finding:F-BAD:1", kind="note",
                entity_type="closure_finding", entity_id="F-BAD",
                at="2026-12-24T10:00:00", actor_role="governor",
                ticket_key="DEMO-1",
                payload={"finding_id": "F-BAD", "ticket_key": "DEMO-1",
                         "source": "council", "summary": "a row no store wrote",
                         "state": "archived"}), 0)

    def start(self, writer=None, keys=("DEMO-1",)):
        self.scope_host = self.host()
        self.bed.receipt("tree-head")
        return self.fresh(writer=writer, keys=keys)

    def fresh(self, writer=None, keys=("DEMO-1",)):
        body = self.bed.config(self.scope_host)[0]["bar"]
        body["db"] = str(self.bed.roots.db)
        body["project"] = self.project(keys=keys)
        return self.hook(self.scope_host, body, writer=writer or Writer())


class Listed(Bed):
    def test_an_open_finding_is_listed_once_and_holds_nothing(self):
        self.record()
        hook = self.start()
        one = self.answer(hook.tick())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved", one["attempt"])
        self.assertEqual(one["findings"]["state"], "posted", one["findings"])
        self.assertEqual(one["findings"]["listed"], 1, one["findings"])
        sent = _listed(self.scope_host)
        self.assertEqual(len(sent), 1, sent)
        self.assertIn("F-COUNCIL-1: a finding with no test", sent[0][1])
        second = self.answer(hook.tick())
        self.assertTrue(second["approved"], second)
        self.assertEqual(second["attempt"]["state"], "already", second["attempt"])
        self.assertEqual(second["findings"]["state"], "already",
                         second["findings"])
        self.assertEqual(len(_listed(self.scope_host)), 1,
                         "the same list was posted twice")
        self.assertTrue(self.scope_host.approved, "the approval was withdrawn")

    def test_a_changed_list_replaces_the_one_before(self):
        self.record()
        hook = self.start()
        first = self.answer(hook.tick())
        self.record("F-COUNCIL-2", "the close-out names no receipt")
        second = self.answer(hook.tick())
        self.assertEqual(second["findings"]["state"], "posted",
                         second["findings"])
        self.assertEqual(second["findings"]["listed"], 2, second["findings"])
        sent = _listed(self.scope_host)
        self.assertEqual(len(sent), 2, sent)
        self.assertNotEqual(sent[0][2], sent[1][2],
                            "a changed list is another object")
        self.assertNotEqual(first["findings"]["key"], second["findings"]["key"])
        self.assertIn("F-COUNCIL-2", sent[1][1])

    def test_a_closed_finding_leaves_the_list(self):
        self.record()
        writer = Writer()
        hook = self.start(writer=writer)
        self.assertEqual(self.answer(hook.tick())["findings"]["state"], "posted")
        self.close()
        one = self.answer(hook.tick())
        self.assertEqual(one["findings"]["state"], "posted", one["findings"])
        self.assertEqual(one["findings"]["listed"], 0, one["findings"])
        import approval
        sent = _listed(self.scope_host)
        self.assertEqual(len(sent), 2, sent)
        self.assertIn(approval.NO_FINDINGS, sent[1][1])
        again = self.answer(hook.tick())
        self.assertEqual(again["findings"]["state"], "already",
                         again["findings"])
        self.assertEqual(len(_listed(self.scope_host)), 2,
                         "the empty list was posted again")

    def test_no_findings_posts_nothing(self):
        one = self.answer(self.start().tick())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["findings"]["state"], "already", one["findings"])
        self.assertEqual(one["findings"]["listed"], 0, one["findings"])
        self.assertEqual(self.scope_host.listed, [], "nothing was posted")

    def test_a_failed_post_is_named_and_the_approval_goes_its_way(self):
        self.record()
        hook = self.start()
        self.scope_host.down = True
        one = self.answer(hook.tick())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["attempt"]["state"], "approved", one["attempt"])
        self.assertEqual(one["findings"]["state"], "unknown", one["findings"])
        self.assertEqual(one["findings"]["code"], "adapter_unknown",
                         one["findings"])
        self.assertEqual(self.scope_host.listed, [], "nothing landed")
        self.scope_host.down = False
        second = self.answer(hook.tick())
        self.assertEqual(second["findings"]["state"], "posted",
                         second["findings"])
        self.assertEqual(len(_listed(self.scope_host)), 1, "not tried again")

    def test_a_reply_that_was_lost_is_settled_by_the_look_up(self):
        self.record()
        hook = self.start()
        self.scope_host.lose = True
        one = self.answer(hook.tick())
        # the send raised after the list landed; the writer's own look-up finds
        # it, which is the one rule for a lost reply (approval r3)
        self.assertEqual(one["findings"]["state"], "posted", one["findings"])
        self.assertEqual(len(_listed(self.scope_host)), 1, "the list landed")
        second = self.answer(hook.tick())
        self.assertEqual(second["findings"]["state"], "already",
                         second["findings"])
        self.assertEqual(len(_listed(self.scope_host)), 1,
                         "the list was posted twice")
        self.assertTrue(second["approved"], second)

    def test_an_unreadable_store_is_named_and_posts_nothing(self):
        self.corrupt()
        one = self.answer(self.start().tick())
        self.assertTrue(one["approved"], one)
        self.assertEqual(one["findings"]["state"], "unread", one["findings"])
        self.assertEqual(one["findings"]["code"], "record_undecodable",
                         one["findings"])
        self.assertEqual(self.scope_host.listed, [],
                         "a failed read was posted as a list")

    def test_another_ticket_s_findings_are_not_listed(self):
        self.record(ticket="DEMO-2")
        one = self.answer(self.start().tick())
        self.assertEqual(one["findings"]["state"], "already", one["findings"])
        self.assertEqual(one["findings"]["listed"], 0, one["findings"])
        self.assertEqual(self.scope_host.listed, [])


if __name__ == "__main__":
    unittest.main()
