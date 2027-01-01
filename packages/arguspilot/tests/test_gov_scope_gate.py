#!/usr/bin/env python3
"""gov/scope_gate.py: the owner's ruling, its directives, its Go and its scope text.

AUT-3 and AUT-4 named four refusals at dispatch and, until this module, nothing
at dispatch asked. Every test here runs the **shipped tick** (`tick.Governor`
over the `fake` adapter family, `gov_kit`'s temporary root) and reads the report:

  * `Unruled` — a ticket the owner ruled no scope about is dispatched as before;
  * `Directive` — an owner directive of the ticket with no write-back row stops
    the start with `directive_unwritten` and one page; written back, the same
    target starts on the next tick;
  * `Go` — a "GO" in the ticket's text with no owner-written register row is
    `go_untracked` (on an unruled ticket too), and one the register backs starts;
  * `Hold` — "do not start <key>" on an **unruled** ticket is `go_held`, one page,
    and no session: these three rules are the ticket's own;
  * `ScopeText` — the twelve documents of the G0 receipt (`docs/g0/manifest.json`,
    imported through the shipped `Ledger.import_manifest`) are read at the
    target's base ref; the text the pin approved starts the target, a document the
    base branch moved tables is `scope_changed` naming it, one the ref does not
    carry is `scope_unread`, and a target of another repository is not judged by
    the pin at all;
  * `OncePerBase` — the documents are read once per base per tick, not once per
    target.

The documents are this checkout's own and the pin is the shipped importer over
them: no hash a test typed.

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
SCOPES = "docs/g0/scopes/"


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
    """One governor per root, built lazily so a test may name its own targets."""

    def setUp(self):
        super().setUp()
        self._gov = None

    def build(self, **over):
        if self._gov is None:
            self._gov = GovCase.governor(self, **over)
        return self._gov

    @property
    def governor(self):
        return self.build()

    @property
    def code_host(self):
        return self.governor._raw_code_host

    @property
    def register(self):
        return self.governor.register()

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
        """The G0 pin, through the shipped importers, over this checkout's receipt."""
        imported = self.register.ledger.import_manifest(
            self.register.connection(), Reply(blobs), REPO, BASE_REF, BASE_SHA,
            pusher="the-owner", at="2026-12-20T08:00:00Z")
        # M-9(a): a pin is its 9 rulings too; a pin without them judges nothing
        self.register.import_rulings(json.loads(blobs[MANIFEST]))
        return imported

    def serve(self, blobs):
        """The documents as the code host states them at the pinned commit."""
        for path, text in blobs.items():
            self.code_host.blobs[(BASE_SHA, path)] = text

    def move_base(self, blobs):
        """The base branch moves one commit on, carrying these documents."""
        sha = adapter_doubles.sha_of("the base branch after the pin")
        self.code_host.shas.add(sha)
        self.code_host.parents[sha] = (BASE_SHA,)
        self.code_host.trees[sha] = "tree-later"
        self.code_host.refs[BASE_REF] = sha
        for path, text in blobs.items():
            self.code_host.blobs[(sha, path)] = text
        return sha

    def ticket_text(self, body):
        import dataclasses
        view = self.governor._raw_tracker.tickets[TICKET]
        self.governor._raw_tracker.tickets[TICKET] = dataclasses.replace(
            view, body=body)

    def answer(self, report):
        """(started targets, refused rows for t-1)."""
        refused = [one for one in report.dispatch["refused"]
                   if one.get("target") == "t-1"]
        return ([one["target"] for one in report.dispatch["started"]], refused)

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

    def test_a_go_on_an_unruled_ticket_with_no_register_row_stops_the_start(self):
        # no scope ruling: the Go rule is the ticket's own and runs unruled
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


class Hold(Base):
    """AUT-3: the owner's "do not start" is the ticket's own, ruled or not."""

    def test_a_do_not_start_line_on_an_unruled_ticket_stops_the_start(self):
        self.ticket_text("the owner wrote:\ndo not start PROJ-2\n")
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(started, [], report.dispatch)
        self.assertEqual([one["code"] for one in refused],
                         [closure_scope.GO_HELD], report.dispatch)
        self.assertIn("PROJ-2", refused[0]["detail"])
        self.assertEqual(len(self.pages(report, closure_scope.GO_HELD)), 1,
                         report.pages)
        self.assertEqual(len(self.governor.host.fake.sessions), 0,
                         "a held ticket opened a session")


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
        # the pin approves the documents at the G0 commit; the base branch has
        # moved on since, and the text read there is no longer the approved one
        self.pin(g0_blobs())
        self.move_base(g0_blobs(moved=MOVED))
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

    def test_a_target_of_another_repository_is_not_judged_by_the_pin(self):
        self.build(targets=[dict(gov_kit.TARGET, repo="org/another")])
        self.assertEqual(self.governor.targets[0]["repo"], "org/another")
        self.pin(g0_blobs())            # the pin names example/assignment
        report = self.tick(self.governor)
        started, refused = self.answer(report)
        self.assertEqual(refused, [], report.dispatch)
        self.assertEqual(started, ["t-1"], report.dispatch)


class OncePerBase(Base):
    """The twelve documents are read once per base per tick, not per target."""

    def test_two_targets_on_one_base_read_the_documents_once(self):
        self.build(targets=[dict(gov_kit.TARGET),
                            dict(gov_kit.TARGET, key="t-2", lane="s7a/lane-b")])
        self.pin(g0_blobs())
        self.move_base(g0_blobs(moved=MOVED))
        inner = self.code_host.read_blob
        reads = []

        def read_blob(rev, path):
            if str(path).startswith(SCOPES):
                reads.append(str(path))
            return inner(rev, path)

        self.code_host.read_blob = read_blob
        report = self.tick(self.governor)
        self.assertEqual([one["target"] for one in report.dispatch["started"]],
                         [], report.dispatch)
        refused = [one for one in report.dispatch["refused"]
                   if one.get("code") == scope_gate.SCOPE_CHANGED]
        self.assertEqual(len(refused), 2, report.dispatch)
        self.assertEqual(len(reads), 12, reads)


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
