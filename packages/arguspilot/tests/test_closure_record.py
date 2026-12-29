#!/usr/bin/env python3
"""S6 P05: the closure record, from the ticket's own text (CLO-1, AB-1, AUT-7).

What is proved here, and by which test:

  * `Verbatim.test_the_rule_s_own_observable_issues_the_record` — the ordinary
    way: the owner's words are an item of their own, bound to a receipt that
    cites them, and the record names the three hashes CLO-1 R24 asks for.
  * `Verbatim.test_a_proxy_receipt_for_the_owner_rule_item_is_refused` — a
    receipt for another item (the green suite) does not satisfy the rule's item:
    the record stays unissued and the refusal names the owner's rule (OM1-16).
  * `Text.test_the_same_text_under_both_flattenings_binds` — the same ticket
    text as a string and as ADF is one hash, so a receipt cited against the
    ticket's words binds in both forms, and both tickets issue.
  * `Items.*` — an item with no passed receipt, or one at another tree or a
    failed one, binds nothing, and the landed tree is required.
  * `Verdict.*` — no verdict, a verdict that does not close, and a waived
    verdict that closes with its waiver ids (AB-1, F4 as corrected).
  * `Residual.*` — the residual set comes from its own source; an unowned
    residual refuses, and a source that is not there or does not read refuses
    instead of reading as "no residuals" (CTL-2).
  * `Findings.*` — an open finding with no owning ticket refuses, and an
    unreadable finding store refuses with its counts (never "no findings").
  * `Rule.*` — the ruling's author decides whether its words are an approval
    (AUT-2), an unknown ruling is refused by the register, and a hand-built
    empty rule is refused.
  * `Evidence.test_a_capture_that_is_not_the_owner_s_is_reported` — a captured
    message travels beside the ruling and is reported, never counted as it.
  * `Current.*` — `is_current` answers "not the record for this ticket" when an
    item changes or the verdict cannot be read.
  * `Publish.test_the_record_hash_is_written_once_and_read_back` — the record
    hash reaches the field in one keyed write, read back; a lost reply is not a
    second write.
  * `Cli.test_the_scene_issues_through_the_shipped_entry_point` — the same path
    through the shipped entry point (its refusal codes are the registry seeds).
  * `Ordinary.test_the_normal_way` — issue, read back, one record per artefact,
    another commit another record.

Every store is a real `control.db` in a temporary directory, copied from one
migrated template. Fixtures are invented: `PROJ-7`, one owner account, one rule.
No network, no live tracker.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
for _path in (str(REPO / "core"), str(REPO / "packages" / "arguspilot"),
              str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_store  # noqa: E402
import closure_record  # noqa: E402
import closure_verdict  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402

RULE = closure_record.SCENE_RULE
TREE = closure_record.SCENE_TREE
COMMIT = closure_record.SCENE_COMMIT
TICKET = closure_record.SCENE_TICKET
VERDICT = {"id": "V-1", "verdict": "PASS", "paths": ["pkg/a.py"],
           "a_tree": "a" * 40, "b_tree": "b" * 40}
LINES = ["## Summary", "a ticket for the record", "## Acceptance",
         "- " + RULE, "- the suite is green", "## Notes", "nothing here"]
BODY = "\n".join(LINES)
ADF = {"type": "doc",
       "content": [{"type": "paragraph",
                    "content": [{"type": "text", "text": line}]}
                   for line in LINES]}
GREEN = "the suite is green"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
_TEMPLATE = {}


def template_store():
    """One empty migrated `control.db`, made once and copied per test."""
    if "path" not in _TEMPLATE:
        directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p05-template-"))
        path = directory / "control.db"
        store = ledger_module.Ledger.create(path, at=closure_record.SCENE_NOW)
        store.close()
        _TEMPLATE["directory"] = directory
        _TEMPLATE["path"] = path
    return _TEMPLATE["path"]


class World:
    """One scene: a real store, its register, its receipts and its adapter."""

    def __init__(self, **overrides):
        self.scene = {"description": BODY,
                      "receipts": [{"id": "R-1", "acceptance_item": RULE},
                                   {"id": "R-2", "acceptance_item": GREEN}],
                      "verdict": dict(VERDICT), "residual": []}
        self.scene.update(overrides)
        self.directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p05-"))
        path = self.directory / "control.db"
        shutil.copyfile(template_store(), path)
        self.built = closure_record.scene_world(self.scene, path)
        self.ledger = self.built["ledger"]
        self.record = self.built["record"]
        self.conn = self.built["conn"]
        self.store = self.built["store"]

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass
        shutil.rmtree(self.directory, ignore_errors=True)

    def issue(self, **overrides):
        values = dict(landed_commit=COMMIT, landed_tree=TREE,
                      ruling_id=self.built["ruling_id"], sprint="s2",
                      residual=closure_record.scene_residual(
                          self.scene.get("residual") or ()),
                      at=closure_record.SCENE_NOW)
        values.update(overrides)
        return self.record.issue(TICKET, **values)


class Base(unittest.TestCase):
    def world(self, **overrides):
        built = World(**overrides)
        self.addCleanup(built.close)
        return built

    def assertRefused(self, code, function, *args, **kwargs):
        with self.assertRaises(closure_record.RecordRefused) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class Verbatim(Base):
    def test_the_rule_s_own_observable_issues_the_record(self):
        world = self.world()
        issued = world.issue()
        record = issued.record
        self.assertEqual(issued.verbatim_item, closure_record.VERBATIM_ITEM)
        self.assertEqual([one["item"] for one in record.items],
                         [closure_record.VERBATIM_ITEM, "A2"])
        # the rule's item is the owner's words verbatim, hashed as its own text
        self.assertEqual(record.items[0]["text_hash"],
                         closure_store.item_text_hash(RULE))
        self.assertEqual(record.items[0]["receipt_id"], "R-1")
        # CLO-1 R24: the acceptance text, the landed commit and the verdict
        self.assertEqual(record.landed_commit, COMMIT)
        self.assertEqual(record.verdict_id, "V-1")
        self.assertEqual(
            record.acceptance_text_hash,
            closure_store.item_text_hash(
                closure_record.acceptance_text(BODY, RULE)))
        self.assertEqual(record.source_id, closure_record.SCENE_SOURCE)
        self.assertEqual(world.store.revision(world.conn, TICKET), 1)
        # the record's own hash recomputes from what the record names, rather
        # than being believed because the field says so (N1: it covers the
        # receipts, what each observed and the source, over sorted lists)
        values = {name: getattr(record, name)
                  for name in closure_store.HASH_FIELDS if name != "items"}
        values["items"] = [dict(one) for one in record.items]
        self.assertEqual(record.record_hash,
                         closure_store.record_hash(values))

    def test_a_proxy_receipt_for_the_owner_rule_item_is_refused(self):
        # only the green suite was observed: a proxy for the rule's item
        world = self.world(receipts=[{"id": "R-2", "acceptance_item": GREEN}])
        refused = self.assertRefused(closure_record.ITEM_UNBOUND, world.issue)
        self.assertIn("owner's rule", refused.detail)
        self.assertIsNone(world.store.current(world.conn, TICKET))
        self.assertEqual(world.store.revision(world.conn, TICKET), 0)


class Text(Base):
    def test_a_plain_description_is_read_as_the_author_typed_it(self):
        # the tracker's text form escapes a plain line that begins with one of
        # its marks; the author typed a heading, so the reader of the record
        # reads the heading, and the record covers the words under it
        world = self.world()
        body = world.built["adapter"].read_ticket(TICKET).body
        self.assertIn("\\## Acceptance", body)
        issued = world.issue()
        self.assertEqual(
            issued.record.acceptance_text_hash,
            closure_store.item_text_hash("- " + RULE + "\n- " + GREEN))

    def test_the_same_text_under_both_flattenings_binds(self):
        plain = self.world(description=BODY).issue()
        adf = self.world(description=ADF).issue()
        self.assertEqual(plain.record.record_hash, adf.record.record_hash)
        self.assertEqual(plain.record.acceptance_text_hash,
                         adf.record.acceptance_text_hash)
        self.assertEqual([one["text_hash"] for one in plain.record.items],
                         [one["text_hash"] for one in adf.record.items])
        self.assertEqual([one["receipt_id"] for one in adf.record.items],
                         ["R-1", "R-2"])
        self.assertEqual(len(adf.record.items), 2)

    def test_a_ticket_with_no_heading_takes_the_whole_text_when_the_ruling_covers_it(self):
        # C2: no acceptance heading refuses, unless the ruling "ticket with no
        # heading" (row D1) covers it: then the WHOLE text is the one item
        world = self.world(description="a ticket with no headings",
                           receipts=[{"id": "R-1", "acceptance_item": RULE},
                                     {"id": "R-2", "acceptance_item":
                                      "a ticket with no headings"}])
        self.assertRefused(closure_record.ACCEPTANCE_TEXT_MISSING, world.issue)
        issued = world.issue(allow_whole_text=True)
        self.assertEqual([one["text"] for one in issued.items],
                         [RULE, "a ticket with no headings"])


class Items(Base):
    def test_an_item_without_a_receipt_stays_unissued(self):
        world = self.world(receipts=[{"id": "R-1", "acceptance_item": RULE}])
        self.assertRefused(closure_record.LANDED_TREE_MISSING, world.issue,
                           landed_tree="  ")
        refused = self.assertRefused(closure_record.ITEM_UNBOUND, world.issue)
        self.assertIn(GREEN, refused.detail)

    def test_a_receipt_at_another_tree_or_a_failed_one_does_not_bind(self):
        world = self.world(receipts=[
            {"id": "R-1", "acceptance_item": RULE, "tree": "8" * 40},
            {"id": "R-2", "acceptance_item": GREEN, "status": "failed"}])
        refused = self.assertRefused(closure_record.ITEM_UNBOUND, world.issue)
        self.assertIn(RULE, refused.detail)
        self.assertIn(GREEN, refused.detail)


class Verdict(Base):
    def test_no_verdict_is_refused(self):
        world = self.world(verdict=None)
        self.assertRefused(closure_record.VERDICT_NOT_USABLE, world.issue)

    def test_a_verdict_that_does_not_close_is_refused(self):
        world = self.world(verdict=dict(VERDICT, verdict="INCOMPLETE",
                                        b_tree=None))
        refused = self.assertRefused(closure_record.VERDICT_NOT_USABLE,
                                     world.issue)
        self.assertIn("no waiver reaches it", refused.detail)

    def test_a_waived_verdict_issues_with_its_waiver_ids(self):
        world = self.world(verdict={
            "id": "V-2", "verdict": "FAIL", "paths": ["pkg/a.py"],
            "items": [["pkg/a.py", "changed"]],
            "waivers": [["pkg/a.py", "jira:comment:2002", "accepted"]]})
        issued = world.issue(sprint=None, verdict_id="V-2")
        self.assertEqual(issued.record.verdict_id, "V-2")
        self.assertEqual(list(issued.record.waiver_ids), ["jira:comment:2002"])


class Residual(Base):
    def test_an_unowned_residual_refuses_the_record(self):
        world = self.world(residual=[{"ticket": TICKET,
                                      "what": "an unpushed commit"}])
        refused = self.assertRefused(closure_record.RESIDUAL_UNOWNED,
                                     world.issue)
        self.assertIn("an unpushed commit", refused.detail)

    def test_a_self_owner_tbd_and_a_bare_owned_flag_own_nothing(self):
        """r31 (15): the rule is P03's `_owned` -- another ticket that exists and
        is not DONE; self, "TBD" and a bare `owned` flag name no such ticket."""
        for row in ({"owner": TICKET}, {"owner": "TBD"}, {"owned": True}):
            world = self.world(residual=[dict({"ticket": TICKET,
                                               "what": "left over"}, **row)])
            refused = self.assertRefused(closure_record.RESIDUAL_UNOWNED,
                                         world.issue)
            self.assertIn("left over", refused.detail)

    def test_an_owner_that_is_done_in_the_store_is_unowned(self):
        world = self.world(residual=[{"ticket": TICKET, "what": "left over",
                                      "owner": "PROJ-9"}])
        world.conn.execute(
            "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
            "VALUES('PROJ-9', 'PROJ-9', 'DONE', 't', 't')")
        world.conn.commit()
        self.assertRefused(closure_record.RESIDUAL_UNOWNED, world.issue)

    def test_a_finding_owned_by_a_done_ticket_is_unowned(self):
        for row in ({"owner": TICKET}, {"owner": "TBD"}, {"owned": True}):
            world = self.world(findings=[dict({"id": "F-1",
                                               "summary": "red"}, **row)])
            self.assertRefused(closure_record.RESIDUAL_UNOWNED, world.issue)

    def test_a_source_not_given_or_unreadable_refuses_with_counts(self):
        world = self.world()
        self.assertRefused(closure_record.RESIDUAL_NOT_GIVEN, world.issue,
                           residual=None)
        refused = self.assertRefused(
            closure_record.RESIDUAL_UNREADABLE, world.issue,
            residual=lambda conn, ticket: {"ok": False,
                                           "counts": {"found": 4, "read": 1,
                                                      "failed": 3}})
        self.assertEqual(refused.counts["failed"], 3)

    def test_an_owned_residual_does_not_hold_the_record(self):
        world = self.world(residual=[{"ticket": TICKET,
                                      "what": "an unpushed commit",
                                      "owner": "PROJ-9"}])
        world.conn.execute(
            "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
            "VALUES('PROJ-9', 'PROJ-9', 'CODING', 't', 't')")
        world.conn.commit()
        self.assertEqual(world.issue().residual["rows"], 1)


class Findings(Base):
    def test_an_open_finding_without_an_owner_refuses(self):
        world = self.world(findings=[{"id": "F-1", "summary": "the suite is red",
                                      "owner": None}])
        refused = self.assertRefused(closure_record.RESIDUAL_UNOWNED,
                                     world.issue)
        self.assertIn("F-1", refused.detail)

    def test_a_closed_finding_does_not_hold_and_an_unreadable_one_refuses(self):
        # r35: only a council finding is closed by a reason, so the one this test
        # closes is the council's; the rest of the node is the unreadable twin
        world = self.world(findings=[{"id": "C-1", "summary": "red",
                                      "source": "council"}],
                           tickets={TICKET: {"state": "INTEGRATE"}})
        world.store.close_finding(world.conn, "C-1", "lead", "not a defect",
                                  expected_revision=1)
        self.assertEqual(world.issue().findings["open"], 0)
        # an event whose payload cannot be decoded is failed, never absent
        world.conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "revision_before, revision_after, payload) VALUES(?, "
            "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), ?, ?, ?, ?, 2, 3, "
            "'not a payload')",
            ("broken:C-1:3", closure_record.SCENE_NOW, "note",
             closure_store.FINDING_ENTITY, "C-1"))
        world.conn.commit()
        refused = self.assertRefused(closure_record.FINDINGS_UNREADABLE,
                                     world.issue)
        self.assertEqual(refused.counts["failed"], 1)


class Rule(Base):
    def test_a_relayed_ruling_is_not_the_owner_s(self):
        world = self.world(ruling={"id": "RU-RELAY-1", "owner_verbatim": RULE,
                                   "author_kind": "relay",
                                   "source_id": "session:s-1"})
        self.assertRefused(closure_record.VERBATIM_NOT_OWNER, world.issue)

    def test_an_unknown_or_emptied_ruling_is_refused(self):
        world = self.world()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            world.issue(ruling_id="RU-NOT-THERE")
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        # a hand-built row: the register's own verification catches it first
        world.conn.execute("UPDATE definitional_rulings SET owner_verbatim='' "
                           "WHERE id=?", (world.built["ruling_id"],))
        world.conn.commit()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            world.issue()
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIsNone(world.store.current(world.conn, TICKET))


class Evidence(Base):
    def test_a_capture_that_is_not_the_owner_s_is_reported(self):
        world = self.world()
        issued = world.issue(evidence={"message_id": "m-1",
                                       "attribution": "unattributed"})
        self.assertIn("unattributed", issued.notes[0])
        self.assertIn("never counted as the owner's", issued.notes[0])
        # the record's source is still the ruling's owner comment
        self.assertEqual(issued.record.source_id, closure_record.SCENE_SOURCE)
        owner = world.issue(evidence={"message_id": "m-2",
                                      "attribution": "owner"})
        self.assertIn("beside", owner.notes[0])
        # an evidence row without an attribution the schema knows is refused
        self.assertRefused(ifc.ARGUMENT_MISSING, world.record.issue, TICKET,
                           COMMIT, TREE, world.built["ruling_id"], sprint="s2",
                           residual=closure_record.scene_residual([]),
                           evidence={"message_id": "m-3", "attribution": "?"})


class Current(Base):
    def test_a_changed_item_or_an_unread_verdict_is_not_current(self):
        world = self.world()
        issued = world.issue()
        verdict = closure_verdict.assess(world.conn, "V-1")
        ok, why = closure_record.is_current(issued.record, BODY, verdict, RULE,
                                            conn=world.conn)
        self.assertTrue(ok, why)
        changed = BODY.replace(GREEN, "the suite is red")
        ok, why = closure_record.is_current(issued.record, changed, verdict,
                                            RULE, conn=world.conn)
        self.assertFalse(ok)
        self.assertIn("acceptance text changed", why)
        ok, why = closure_record.is_current(issued.record, BODY, None, RULE,
                                            conn=world.conn)
        self.assertFalse(ok)
        self.assertIn("was not read", why)

    def test_a_record_naming_no_verdict_and_no_waiver_is_not_current(self):
        """AB-1#10 (audit-ja4): `is_current`'s own no-verdict/no-waiver branch.

        A record written by an older release names neither a verdict nor a
        waiver; the Done gate and `closing._fresh` read `is_current`, and the
        record is not the record for this ticket. The cut (`elif False:`) makes
        that record current and this node red.
        """
        world = self.world()
        issued = world.issue()
        # a record an older release wrote: the current store refuses to create
        # one (`record_incomplete`), so the row is the shape itself
        import closure_store
        legacy = closure_store.Record(
            ticket_key=TICKET, revision=issued.record.revision,
            action="issued", acceptance_text_hash=issued.record.acceptance_text_hash,
            landed_commit=issued.record.landed_commit, verdict_id=None,
            waiver_ids=(), items=(), record_hash="0" * 64,
            issued_at="2026-12-01T00:00:00Z", issued_by="governor",
            source_id=issued.record.source_id, reason="", serial=0)
        ok, why = closure_record.is_current(legacy, BODY, None, RULE,
                                            conn=world.conn)
        self.assertFalse(ok, "a record with no verdict and no waiver is current")
        self.assertIn("no verdict and no waiver", why)


    def test_a_record_with_a_waiver_and_no_verdict_is_current(self):
        """AB-1#1/#10's waiver half (audit-jc8): a waiver lets the Done through.

        A record issued with no verdict but an owner's per-item waiver is current
        -- the `elif not tuple(record.waiver_ids or ())` branch's *other* side.
        The cut (`elif True:`) refuses it and this node reds.
        """
        world = self.world()
        issued = world.issue()
        import closure_store
        waived = closure_store.Record(
            ticket_key=TICKET, revision=issued.record.revision,
            action="issued",
            acceptance_text_hash=issued.record.acceptance_text_hash,
            landed_commit=issued.record.landed_commit, verdict_id=None,
            waiver_ids=("jira:comment:2002",), items=(),
            record_hash="0" * 64, issued_at="2026-12-01T00:00:00Z",
            issued_by="governor", source_id=issued.record.source_id, reason="",
            serial=0)
        ok, why = closure_record.is_current(waived, BODY, None, RULE,
                                            conn=world.conn)
        self.assertTrue(ok, why)


class Mutants(Base):
    """One named test per mutant of review 1 that lands in this module (C8)."""

    def test_a_receipt_of_another_ticket_binds_nothing(self):
        """Mutant: the receipts of another ticket bind (no ticket filter)."""
        world = self.world(tickets={TICKET: {}, "PROJ-8": {}},
                           receipts=[{"id": "R-1", "acceptance_item": RULE,
                                      "ticket": "PROJ-8"},
                                     {"id": "R-2", "acceptance_item": GREEN,
                                      "ticket": "PROJ-8"}])
        refused = self.assertRefused(closure_record.ITEM_UNBOUND, world.issue)
        self.assertIn(RULE, refused.detail)
        self.assertIsNone(world.store.current(world.conn, TICKET))

    def test_a_receipt_row_that_does_not_describe_itself_binds_nothing(self):
        """Mutant: the receipt is not validated before it binds."""
        world = self.world()
        # a row the store never wrote: its own evidence hash no longer describes
        # it, and a receipt that does not describe itself is evidence of nothing
        world.conn.execute(
            "INSERT INTO receipts SELECT 'R-0', ticket_key, run_id, "
            "acceptance_item || ' ', assignment_id, provider_kind, provider_id, "
            "origin, input_hash, artifact_hash, tree_hash, observed_tree_hash, "
            "terminal_status, verified_tree, usage_id, usage_state, issued_by, "
            "issued_at, 'not the hash of this row' FROM receipts WHERE id='R-2'")
        world.conn.commit()
        refused = self.assertRefused(closure_record.RECEIPTS_UNREADABLE,
                                     world.issue)
        self.assertIn("does not verify", refused.detail)
        self.assertIsNone(world.store.current(world.conn, TICKET))

    def test_the_owner_s_rule_is_in_the_acceptance_hash(self):
        """Mutant: the owner's rule left out of the acceptance hash."""
        body = "## Acceptance\n- " + GREEN
        world = self.world(description=body,
                           receipts=[{"id": "R-1", "acceptance_item": RULE},
                                     {"id": "R-2", "acceptance_item": GREEN}])
        issued = world.issue()
        # the text the record covers is the section and the owner's words
        # appended, hashed as one text: not the section alone
        self.assertEqual(
            issued.record.acceptance_text_hash,
            closure_store.item_text_hash("- " + GREEN + "\n" + RULE))
        self.assertEqual([one["item"] for one in issued.record.items],
                         [closure_record.VERBATIM_ITEM, "A2"])

    def test_an_unusable_verdict_is_not_current(self):
        """Mutant: is_current accepts a verdict that does not close."""
        world = self.world(verdict={"id": "V-1", "verdict": "FAIL",
                                    "paths": ["pkg/a.py"],
                                    "items": [["pkg/a.py", "changed"]],
                                    "a_tree": "a" * 40, "b_tree": "b" * 40})
        text = closure_record.acceptance_text(BODY, RULE)
        world.store.issue_record(world.conn, TICKET, text, COMMIT, 0,
                                 verdict_id="V-1",
                                 items=[("A1", RULE, "R-1", "art")],
                                 at=closure_record.SCENE_NOW)
        record = world.store.current(world.conn, TICKET)
        verdict = closure_verdict.assess(world.conn, "V-1")
        self.assertFalse(verdict.usable)
        ok, why = closure_record.is_current(record, BODY, verdict, RULE,
                                            conn=world.conn)
        self.assertFalse(ok)
        self.assertIn("no longer closes", why)


class Field:
    """A tracker whose field write is the closure record's own field, with a version."""

    def __init__(self, *, down=False, overwrite_after=None):
        self.fields = {}
        self.versions = {}
        self.keys = {}
        self.notes = {}
        self.down = down
        self.overwrite_after = overwrite_after
        self.writes = []

    def read_field(self, key, field):
        value = self.fields.get((key, field), "")
        version = self.versions.get((key, field), "v0")
        return ifc.FieldView(value=value, version=version)

    def set_field(self, key, field, value, expected_version, intent_key):
        self.writes.append((key, field, value, expected_version, intent_key))
        if self.down:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.ADAPTER_REFUSED, "the ticket is gone")
        current = self.versions.get((key, field), "v0")
        if expected_version != current:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.VERSION_CONFLICT, field)
        self.fields[(key, field)] = value
        held = value if self.overwrite_after is None else self.overwrite_after
        self.versions[(key, field)] = "v-" + (held or "")[:8]
        # the key lives in a note comment on the ticket, written after the field;
        # the comment's own `key` is the intent key a listing looks for
        self.notes.setdefault(key, []).append(
            ifc.Comment("note-" + str(len(self.writes)), "agent-account-1",
                        "2026-12-24T10:00:00", body=intent_key,
                        key=intent_key))
        digest = hashlib.sha256((held or "").encode("utf-8")).hexdigest()
        self.keys[intent_key] = ifc.Found(intent_key, "field-" + key, "field",
                                          body_hash=digest)
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="field-" + key, read_back=value)

    def read_comments(self, key):
        return list(self.notes.get(key, ()))

    def lookup_by_key(self, intent_key):
        found = self.keys.get(intent_key)
        if found is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return found


class Publish(Base):
    def publishes(self, world, record, tracker):
        """A real gate and a real RemoteWriter over the world's own store."""
        gate = outbound_gate.OutboundGate(conn=world.conn, lane="s6/p05",
                                         policy=POLICY)
        adapter = gate.gated_tracker(tracker)
        leases = leases_module.LeaseStore(
            world.built["path"],
            clock=lambda: remote_writes._iso(__import__("time").time()))
        writer = remote_writes.RemoteWriter(
            world.built["path"], lane="s6/p05", policy=POLICY,
            repo="example/repo", settle_seconds=30,
            sleep=lambda _seconds: None, lease_store=leases)
        self.addCleanup(writer.close)
        return writer, adapter

    def test_the_record_hash_is_written_once_and_read_back(self):
        world = self.world()
        issued = world.issue()
        tracker = Field()
        writer, adapter = self.publishes(world, issued.record, tracker)
        out = world.record.publish(issued.record, writer, adapter)
        self.assertEqual(out["value"], issued.record.record_hash)
        self.assertEqual(tracker.fields[(TICKET, closure_record.FIELD)],
                         issued.record.record_hash)
        self.assertEqual(len(tracker.writes), 1)
        # the same key twice is one write (LED-4), and the reply is read back
        again = world.record.publish(issued.record, writer, adapter)
        self.assertEqual(again["intent_key"], out["intent_key"])
        self.assertFalse(again["sent"])
        self.assertEqual(len(tracker.writes), 1)
        # one intent row for it, confirmed
        rows = world.conn.execute(
            "SELECT state, kind FROM remote_write_intents WHERE key=?",
            (out["intent_key"],)).fetchall()
        self.assertEqual([(row["kind"], row["state"]) for row in rows],
                         [("field_write", "CONFIRMED")])

    def test_a_write_the_lookup_never_finds_is_not_a_publish(self):
        world = self.world()
        issued = world.issue()

        class Lost(Field):
            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING, intent_key)

        tracker = Lost()
        writer, adapter = self.publishes(world, issued.record, tracker)
        self.assertRefused(closure_record.RECORD_UNPUBLISHED,
                           world.record.publish, issued.record, writer, adapter)
        self.assertEqual(len(tracker.writes), 1)

    def test_a_field_somebody_overwrote_is_not_ours(self):
        # landed and overwritten: a settled end, and the value there is not ours
        world = self.world()
        issued = world.issue()
        tracker = Field(overwrite_after="another record")
        writer, adapter = self.publishes(world, issued.record, tracker)
        refused = self.assertRefused(closure_record.FIELD_OVERWRITTEN,
                                     world.record.publish, issued.record,
                                     writer, adapter)
        self.assertIn("not ours", refused.detail)
        self.assertEqual(len(tracker.writes), 1)


class Cli(Base):
    def test_the_db_mode_reads_a_record_the_default_clock_wrote(self):
        # the shipped read path: a real control.db, the module's own default
        # clock, no scene and no injected transport
        from _support import run_module
        world = self.world()
        issued = world.issue(at="")
        done = run_module("closure_record.py", "--db",
                          str(world.built["path"]), "--ticket", TICKET)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertTrue(body["ok"])
        self.assertEqual(body["record"]["record_hash"],
                         issued.record.record_hash)
        self.assertEqual(body["counts"], {"found": 1, "read": 1, "failed": 0})

    def test_the_scene_issue_refuses_a_residual_owned_by_a_done_ticket(self):
        """r31 (15) at the shipped entry point: `--scene`, a closed owner."""
        from _support import run_module
        scene = {"case": "issue", "description": BODY,
                 "receipts": [{"id": "R-1", "acceptance_item": RULE},
                              {"id": "R-2", "acceptance_item": GREEN}],
                 "verdict": dict(VERDICT),
                 "tickets": {TICKET: {"state": "INTEGRATE"},
                             "PROJ-9": {"state": "DONE"}},
                 "residual": [{"ticket": TICKET, "what": "left over",
                               "owner": "PROJ-9"}]}
        directory = Path(tempfile.mkdtemp(prefix="bvh-s6-p05-scene-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "scene.json"
        path.write_text(json.dumps(scene), encoding="utf-8")
        done = run_module("closure_record.py", "--scene", str(path))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["code"], closure_record.RESIDUAL_UNOWNED)

    def test_the_db_mode_names_a_ticket_with_no_record(self):
        # the read succeeded and there is no record: named as such, neither a
        # record nor an error, and the counts say what was found
        from _support import run_module
        world = self.world()
        done = run_module("closure_record.py", "--db",
                          str(world.built["path"]), "--ticket", "PROJ-404")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = json.loads(done.stdout)
        self.assertIsNone(body["record"])
        self.assertEqual(body["counts"], {"found": 0, "read": 0, "failed": 0})


class OrdinarShapes(Base):
    def test_a_wrong_shaped_scene_is_one_typed_refusal(self):
        good = {"case": "issue", "description": BODY,
                "receipts": [{"id": "R-1", "acceptance_item": RULE}],
                "verdict": dict(VERDICT), "residual": []}
        bad = {"receipts": 5, "verdict": [1], "receipts2": None,
               "findings": 7}
        for name, value in (("receipts", 5), ("verdict", [1]),
                            ("findings", 7), ("tickets", [1])):
            scene = dict(good)
            scene[name] = value
            with self.assertRaises(closure_record.RecordRefused) as caught:
                closure_record.run_scene(scene)
            self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID,
                             str(caught.exception))
            self.assertIn(name, caught.exception.detail)
        with self.assertRaises(closure_record.RecordRefused) as caught:
            closure_record.run_scene(["not an object"])
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertEqual(bad["receipts2"], None)


class Ordinary(Base):
    def test_the_normal_way(self):
        world = self.world()
        issued = world.issue()
        reading = world.record.reading(TICKET)
        self.assertTrue(reading.ok)
        self.assertEqual(reading.counts, {"found": 1, "read": 1, "failed": 0})
        self.assertEqual(reading.rows[0].record_hash,
                         issued.record.record_hash)
        self.assertEqual(world.record.current(TICKET).record_hash,
                         issued.record.record_hash)
        # one record per ticket and artefact: asking again reads it back
        again = world.issue()
        self.assertEqual(again.record.record_hash, issued.record.record_hash)
        events = world.conn.execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='closure_record' "
            "AND entity_id=?", (TICKET,)).fetchone()[0]
        self.assertEqual(events, 1)
        # another landed commit is another record, at the moved revision
        other = world.issue(landed_commit="4" * 40)
        self.assertNotEqual(other.record.record_hash, issued.record.record_hash)
        self.assertEqual(world.record.reading(TICKET).counts,
                         {"found": 2, "read": 2, "failed": 0})


if __name__ == "__main__":
    unittest.main()
