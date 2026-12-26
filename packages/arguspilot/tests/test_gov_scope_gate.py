#!/usr/bin/env python3
"""gov/scope_gate.py: the owner's scope, its directives and its Go, at the tick.

AUT-3 and AUT-4 named four refusals at dispatch and, until this module, nothing
at dispatch asked: `closure_scope.dispatch_verdict` and
`AuthorityRegister.scope_approved` were reached by their own CLIs and by tests.
Every test here runs the **shipped tick** (`tick.Governor(config)` over the
`fake` adapter family, `gov_kit`'s temporary root) and reads the report:

  * `Unruled` — a ticket whose owner ruled no scope is dispatched as before: the
    gate judges the owner's ruling and nothing else;
  * `Directive` — an owner directive of the ticket with no write-back row stops
    the start with `directive_unwritten` and one page; written back, the same
    target starts on the next tick;
  * `Go` — the ticket's own text carries a "GO" no owner-written register row
    backs: `go_untracked` and one page;
  * `ScopeText` — the twelve scope documents of the G0 receipt (`docs/g0/
    manifest.json`, imported through the shipped `Ledger.import_manifest`) are
    read at the pinned ref through the governor's own code host; the text the pin
    approved starts the target, a document that moved is `scope_changed` naming
    the scope, and a document the ref does not carry is `scope_unread`.

The documents are this checkout's own: the pin is the shipped importer over the
G0 receipt, never a hash a test typed.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_scope_gate.py" -v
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
import closure_scope  # noqa: E402
import interfaces as ifc  # noqa: E402
import scope_gate  # noqa: E402

TICKET = adapter_doubles.TICKET
BASE_REF = adapter_doubles.BASE_REF
BASE_SHA = adapter_doubles.BASE_SHA
REPO = "example/assignment"
ROOT = Path(__file__).resolve().parents[3]
MANIFEST = "docs/g0/manifest.json"
MOVED = "docs/g0/scopes/S2.md"


class Reply:
    """The pinned revision's blobs: this checkout's own G0 receipt."""

    def __init__(self, blobs):
        self.blobs = dict(blobs)

    def read_blob(self, rev, path):
        if path not in self.blobs:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.KEY_LOOKUP_MISSING, path)
        return self.blobs[path]


def g0_blobs(moved=None, missing=None):
    """The receipt's manifest and the twelve scope documents, as committed."""
    raw = (ROOT / MANIFEST).read_bytes()
    rows = json.loads(raw.decode("utf-8"))
    blobs = {MANIFEST: raw}
    for entry in rows["scopes"]:
        blobs[entry["file"]] = (ROOT / entry["file"]).read_bytes()
    if moved is not None:
        blobs[moved] = blobs[moved] + b"\n# moved after the approval\n"
    if missing is not None:
        blobs.pop(missing, None)
    return blobs


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self.governor = self.governor()
        self.host = self.governor._raw_code_host
        self.register = self.governor.register()

    # -- the owner's own rows, through the register's writers ---------------
    def ruling(self, ruling_id, text, kind="scope", source="jira:comment:1001",
               author="owner"):
        return self.register.record_ruling(ifc.Ruling(
            ruling_id=ruling_id, kind=kind, text=text, text_hash="",
            source_id=source, author_kind=author,
            created_at="2026-12-20T09:00:00"))

    def scope(self):
        return self.ruling("SCOPE-1", "SCOPE: packages/arguspilot/**\n")

    def pin(self, blobs):
        """The G0 pin, through the shipped importer, over this checkout's receipt."""
        return self.register.ledger.import_manifest(
            self.register.connection(), Reply(blobs), REPO, BASE_REF, BASE_SHA,
            pusher="the-owner", at="2026-12-20T08:00:00Z")

    def serve(self, blobs):
        """The same documents as the code host states them at the pinned ref."""
        for path, text in blobs.items():
            self.host.blobs[(BASE_SHA, path)] = text

    def ticket_text(self, body):
        view = self.governor._raw_tracker.tickets[TICKET]
        import dataclasses
        self.governor._raw_tracker.tickets[TICKET] = dataclasses.replace(
            view, body=body)

    def answer(self, report):
        """(started targets, refused rows for t-1, the pages for one code)."""
        refused = [one for one in report.dispatch["refused"]
                   if one.get("target") == "t-1"]
        return ([one["target"] for one in report.dispatch["started"]],
                refused)

    def pages(self, report, code):
        return [one for one in report.pages if one.get("code") == code]


class Unruled(Base):
    """A ticket the owner ruled nothing about starts as before."""

    def test_a_ticket_with_no_scope_ruling_starts(self):
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, ["t-1"], report.dispatch)
        self.assertEqual(refused, [], report.dispatch)
        for code in (closure_scope.DIRECTIVE_UNWRITTEN,
                     closure_scope.GO_UNTRACKED, scope_gate.SCOPE_CHANGED):
            self.assertEqual(self.pages(report, code), [], report.pages)


class Directive(Base):
    """AUT-3 / 5.1 #33: the write-back comes before the dispatch."""

    def test_a_directive_not_written_back_stops_the_start_and_pages_once(self):
        self.scope()
        text = "GO: PROJ-2\nuse the shared scanner\n"
        self.ruling("DIR-1", text, kind="directive",
                    source="jira:comment:1002")
        directive = self.register.record_directive("DIR-1", text,
                                                   ticket_key=TICKET)
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.DIRECTIVE_UNWRITTEN], report.dispatch)
        pages = self.pages(report, closure_scope.DIRECTIVE_UNWRITTEN)
        self.assertEqual(len(pages), 1, report.pages)
        self.assertEqual(pages[0]["state"], "delivered", pages)

        # the twin: written back to its ticket, the same target starts
        self.register.mark_directive_written_back(directive["id"],
                                                 "jira:comment:3001")
        again = self.tick(self.governor)
        self.assertEqual(self.answer(again)[0], ["t-1"], again.dispatch)


class Go(Base):
    """AUT-3 / 5.1 #53: a word in the ticket's text is data, not a directive."""

    def test_a_go_on_the_ticket_with_no_register_row_stops_the_start(self):
        self.scope()
        self.ticket_text("the owner wrote:\nGO PROJ-2\n")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.GO_UNTRACKED], report.dispatch)
        self.assertIn("PROJ-2", refused[0]["detail"])
        self.assertEqual(len(self.pages(report, closure_scope.GO_UNTRACKED)), 1,
                         report.pages)

    def test_a_go_the_register_backs_lets_the_item_start(self):
        self.scope()
        text = "GO PROJ-2\n"
        self.ruling("DIR-2", text, kind="directive", source="jira:comment:1003")
        directive = self.register.record_directive("DIR-2", text,
                                                   ticket_key=TICKET)
        self.register.mark_directive_written_back(directive["id"],
                                                 "jira:comment:3002")
        self.ticket_text("the owner wrote:\nGO PROJ-2\n")
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], ["t-1"],
                         (report.dispatch, report.pages))


class ScopeText(Base):
    """AUT-2: a scope changed after the G0 manifest is not approved."""

    def test_the_scope_text_the_pin_approved_lets_the_item_start(self):
        blobs = g0_blobs()
        self.pin(blobs)
        self.serve(blobs)
        report = self.tick(self.governor)
        self.assertEqual(self.answer(report)[0], ["t-1"],
                         (report.dispatch, report.pages))

    def test_a_scope_document_that_moved_stops_the_start_naming_it(self):
        self.pin(g0_blobs())
        self.serve(g0_blobs(moved=MOVED))
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [scope_gate.SCOPE_CHANGED], report.dispatch)
        self.assertEqual(refused[0]["subject"], "S2")
        self.assertEqual(len(self.pages(report, scope_gate.SCOPE_CHANGED)), 1,
                         report.pages)

    def test_a_scope_document_the_ref_does_not_carry_stops_the_start(self):
        self.pin(g0_blobs())
        self.serve(g0_blobs(missing="docs/g0/scopes/S9.md"
                            if (ROOT / "docs/g0/scopes/S9.md").is_file()
                            else "docs/g0/scopes/S-PLN.md"))
        report = self.tick(self.governor)
        _started, refused = self.answer(report)
        self.assertEqual([one["code"] for one in refused],
                         [scope_gate.SCOPE_UNREAD], report.dispatch)
        self.assertEqual(len(self.pages(report, scope_gate.SCOPE_UNREAD)), 1,
                         report.pages)


class Unreadable(Base):
    """A pin the register cannot read is a refusal, never "nothing approved"."""

    def test_a_pin_with_no_import_event_stops_the_start_naming_its_code(self):
        conn = self.register.connection()
        conn.execute(
            "INSERT INTO g0_manifest(id, repo, ref, sha, pusher, scope_count, "
            "ruling_count, imported_at) VALUES(?,?,?,?,?,?,?,?)",
            ("g0-broken", REPO, BASE_REF, "a" * 40, "the-owner", 12, 9,
             "2026-12-20T08:00:00"))
        conn.commit()
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [ifc.SCHEMA_REFUSED], report.dispatch)


if __name__ == "__main__":
    unittest.main()
