#!/usr/bin/env python3
"""closure_record — the closure record, issued from the ticket's own text.

CLO-1, AB-1 and AUT-7 in one call. A record is issued for **one artefact**, and
it names the three things CLO-1 R24 asks for: the acceptance text's hash, the
landed commit, and the A/B verdict (or the owner's per-item waivers). What the
record *binds* is the acceptance items, each with the hash of its own text, each
to one passed receipt at the landed tree.

Four rules, and what holds each:

1. **The acceptance items are the tracker's own words.** The ticket's
   description is read through the tracker adapter and the item list is parsed
   from it: the lines under the ticket's acceptance heading, one item each. The
   text arrives either as a string or as ADF, and both go through **one**
   flattening (`jira_plan.text_of`) and **one** canonicalisation, so the same
   ticket text under both forms is the same hash — otherwise a receipt that
   cites the owner's words would bind in one form and not in the other, and the
   ticket's own text would decide whether a ticket can close.
2. **The owner's verbatim rule is an acceptance item of its own (AUT-7).** The
   rule's words are read from the definitional ruling (`acceptance_text`), never
   from the ticket's text or the lane's summary. Its text is kept verbatim: the
   record carries the ruling's own words as one item, and when the ticket's text
   does not carry them the rule is appended to the acceptance text, so the
   record's hash covers it in both cases. The ruling's author must be the owner
   (AUT-2), and the record carries that source id.
3. **A record closes only when every item, finding, residual and verdict is read
   and settled at that moment.** Each item needs its **own** passed receipt at
   the landed tree — a receipt for another item, or for another tree, binds
   nothing (`item_unbound`), which is how a proxy measure for the rule's own
   observable is refused (OM1-16). An open finding with no owning ticket refuses
   (`residual_unowned`, CLO-3); the residual set is read from the store's own
   residual source and never from the closer's list, and a source that is not
   there refuses (`residual_not_given`) instead of reading as "no residuals"
   (CTL-2). A verdict that is not reportable and usable refuses
   (`verdict_not_usable`, AB-1 through `closure_verdict`, the one reader).
4. **The record is one event, and it is read again where it is written.** The
   record is appended through `closure_store` inside the ledger's unit, with the
   revision compared where the event is written: a record issued on a revision
   that moved writes nothing. Success is only returned after COMMIT returned.

`current()` is the reader the Done gate (P06) and the invalidation check (P07)
both ask; `is_current()` is the one comparison of a record against the text, the
commit and the verdict it was issued for, so a stale record cannot be mistaken
for a live one.

**What this module does not do.** It does not clear a record or withdraw an ask
(P07), does not decide who may close (P06), and does not read the code host: the
landed commit and its tree are the caller's facts, taken together and named in
the record. A field write (`publish`) carries the record hash to the tracker
through the gated adapter; `REMOTE_WRITE_KINDS` has no field kind, so there is
no remote-write intent row for it (reported to the lead, not repaired here).

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
_GOV = os.path.join(_HERE, "gov")
for _path in (_CORE, _HERE, _GOV):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import closure_store  # noqa: E402
import closure_residual  # noqa: E402
import closure_verdict  # noqa: E402
import definitional as definitional_module  # noqa: E402
import owner_rule  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_plan  # noqa: E402
import ledger as ledger_module  # noqa: E402
import receipt_store as receipts_module  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureRecord"
#: Every keyed remote write carries this prefix (LED-4); a field write too.
KEY_PREFIX = "bvh:"
#: The controls this module ships (CTL-1); core/control_registry.py scans it.
CONTROLS = ("ctl-s6-verbatim-item", "ctl-s6-record-verdict",
            "ctl-s6-residual-unowned")
#: The tracker field the record hash is carried in (CLO-1, CFG-2's validator).
FIELD = "closure_record"
#: The item id the owner's verbatim rule takes when the ticket does not carry it.
VERBATIM_ITEM = "verbatim-rule"

VERBATIM_NOT_OWNER = "verbatim_not_owner"
ACCEPTANCE_AMBIGUOUS = "acceptance_ambiguous"
ACCEPTANCE_TEXT_MISSING = "acceptance_text_missing"
ACCEPTANCE_FOREIGN_TEXT = "acceptance_foreign_text"
ACCEPTANCE_NO_ITEM = "acceptance_no_item"
ITEM_UNBOUND = "item_unbound"
#: The receipt an item binds was made for another Proof (item_receipts' own code).
PROOF_CHANGED = "proof_changed"
RECEIPTS_UNREADABLE = "receipts_unreadable"
FINDINGS_UNREADABLE = "findings_unreadable"
RESIDUAL_NOT_GIVEN = "residual_not_given"
RESIDUAL_UNREADABLE = "residual_unreadable"
RESIDUAL_UNOWNED = "residual_unowned"
VERDICT_NOT_USABLE = "verdict_not_usable"
FIELD_OVERWRITTEN = "field_overwritten"
RECORD_UNPUBLISHED = "record_unpublished"
LANDED_TREE_MISSING = "landed_tree_missing"

CODES = (VERBATIM_NOT_OWNER, ACCEPTANCE_AMBIGUOUS, ACCEPTANCE_TEXT_MISSING,
         ACCEPTANCE_FOREIGN_TEXT, ACCEPTANCE_NO_ITEM,
         ITEM_UNBOUND, RECEIPTS_UNREADABLE, FINDINGS_UNREADABLE,
         RESIDUAL_NOT_GIVEN, RESIDUAL_UNREADABLE, RESIDUAL_UNOWNED,
         VERDICT_NOT_USABLE, RECORD_UNPUBLISHED, FIELD_OVERWRITTEN,
         LANDED_TREE_MISSING, PROOF_CHANGED)
REFUSALS = set(ifc.CODES) | set(CODES)
#: The codes the store raises are the store's own and travel unchanged.
STORE_CODES = set(closure_store.CODES) | set(closure_verdict.CODES)


class RecordRefused(RuntimeError):
    """A named refusal: a code a consumer switches on, the call, the detail."""

    def __init__(self, call, code, detail=None, counts=None):
        if code not in REFUSALS:
            raise ValueError("%r is not a documented refusal code of %s"
                             % (code, INTERFACE))
        self.call = str(call)
        self.code = code
        self.detail = detail
        self.counts = dict(counts or {})
        parts = ["%s.%s refused: %s" % (INTERFACE, self.call, code)]
        if self.counts:
            parts.append("found %d, read %d, failed %d"
                         % tuple(self.counts.get(name, 0)
                                 for name in ("found", "read", "failed")))
        if detail:
            parts.append(str(detail))
        super().__init__(": ".join(parts))


def _now():
    return __import__("time").strftime("%Y-%m-%dT%H:%M:%S",
                                       __import__("time").gmtime())


def _text(call, name, value, required=False):
    if value is None:
        if required:
            raise RecordRefused(call, ifc.ARGUMENT_MISSING, "%s is required"
                                % name)
        return None
    if not isinstance(value, str):
        raise RecordRefused(call, ifc.ARGUMENT_MISSING,
                            "%s must be a str, not %s"
                            % (name, type(value).__name__))
    if required and not value.strip():
        raise RecordRefused(call, ifc.ARGUMENT_MISSING, "no %s given" % name)
    if value.startswith("\ufeff"):
        raise RecordRefused(call, ifc.ARGUMENT_MISSING,
                            "%s starts with a byte-order mark" % name)
    return value


# ---------------------------------------------------------------------------
# The ticket's own words: one flattening, one canonicalisation, one item list.
# ---------------------------------------------------------------------------

#: The heading that starts a ticket's acceptance text: `Acceptance`,
#: `## Acceptance criteria`, `> **Acceptance:**`.
ACCEPTANCE_HEADING = re.compile(r"^[ \t>#*]*(?P<label>acceptance)[^\n]*$",
                                re.IGNORECASE)
#: The next heading ends the section; a `#`-line, or a `---` rule.
NEXT_HEADING = re.compile(r"^[ \t>]*#{1,6}[ \t]")
#: One item: a bullet, a numbered line, or (when the section has no bullets) a
#: plain line. The marker is not part of the item's text.
BULLET = re.compile(r"^[ \t>]*(?:[-*+]|[0-9]{1,2}[.)])[ \t]+(?P<text>\S.*?)[ \t]*$")
#: A heading, in either form a tracker writes: `## Acceptance` or `h2. Acceptance`.
HEADING = re.compile(r"^(?P<hashes>#{1,6})[ \t]+(?P<heading>.*\S)[ \t]*$"
                     r"|^[ \t]*h(?P<level>[1-6])\.[ \t]+(?P<heading2>.*\S)[ \t]*$")
#: The one closed list of heading words an acceptance section may carry (C2).
ACCEPTANCE_TITLES = ("acceptance", "acceptance criteria", "acceptance text",
                     "definition of done", "done when", "done criteria")
#: A box an author ticked, or left empty: it is not part of the item's text.
BOX = re.compile(r"^\[[ xX]\][ \t]+")
#: The marks `tracker_text` escapes on a plain line; a leading backslash before
#: one of them is that escape, not text the author typed.
ESCAPED_MARKS = ("#", "> ", "- ", "```", "~~")


def heading_of(line):
    """(level, title) of a heading line, or None; `## X` and `h2. X` alike."""
    match = HEADING.match(line or "")
    if not match:
        return None
    if match.group("hashes"):
        return len(match.group("hashes")), match.group("heading").strip()
    return int(match.group("level")), match.group("heading2").strip()


def _acceptance_title(title):
    """Is this heading one of the closed list of acceptance words (C2)?"""
    clean = (title or "").strip().rstrip(":").strip().lower()
    clean = re.sub(r"[*_`]", "", clean).strip()
    return clean in ACCEPTANCE_TITLES


def parse_acceptance(body, allow_whole_text=False):
    """One parser over the ticket's text: the acceptance section and its items.

    The section runs to the next heading of the same or a higher level, so a
    sub-heading belongs to it; a bullet starts an item and a following plain
    line continues it; a section with no bullet takes its plain lines as items.
    More than one acceptance section, a section with no item, and text that is
    neither a heading nor an item each refuse with the line named. No section at
    all refuses too, unless the caller's ruling covers a ticket with no heading
    (`allow_whole_text`): then the whole text is the one item, never nothing.
    """
    text = canonical_text(plain_text(body))
    lines = text.split("\n") if text else []
    heads = [(index, heading_of(line)) for index, line in enumerate(lines)]
    heads = [(index, one[0], one[1]) for index, one in heads if one]
    accept = [one for one in heads if _acceptance_title(one[2])]
    if len(accept) > 1:
        return {"ok": False, "code": ACCEPTANCE_AMBIGUOUS,
                "detail": "more than one acceptance heading: line(s) %s"
                          % [one[0] + 1 for one in accept]}
    if not accept:
        if allow_whole_text and text.strip():
            return {"ok": True, "section": text, "items": [text]}
        return {"ok": False, "code": ACCEPTANCE_TEXT_MISSING,
                "detail": "no acceptance heading in the ticket's text"}
    start, level, _title = accept[0]
    end = len(lines)
    for index, other_level, _other in heads:
        if index > start and other_level <= level:
            end = index
            break
    body_lines = lines[start + 1:end]
    section = canonical_text("\n".join(body_lines))
    items, bad = _section_items(body_lines, start)
    if bad is not None:
        return {"ok": False, "code": ACCEPTANCE_FOREIGN_TEXT,
                "detail": "line %d is neither a heading nor an item: %r"
                          % (bad[0], bad[1])}
    if not items:
        return {"ok": False, "code": ACCEPTANCE_NO_ITEM,
                "detail": "the acceptance section at line %d has no item"
                          % (start + 1)}
    return {"ok": True, "section": section, "items": items}


def _section_items(body_lines, start):
    """(items, the first line that is neither heading nor item or None)."""
    bullets = []
    for offset, line in enumerate(body_lines):
        if heading_of(line) is not None or not line.strip():
            continue
        match = BULLET.match(line)
        if match:
            bullets.append((offset, BOX.sub("", match.group("text")).strip()))
    if not bullets:
        # no bullet at all: every plain line is one item of its own
        items = []
        for offset, line in enumerate(body_lines):
            if heading_of(line) is not None or not line.strip():
                continue
            items.append(line.strip())
        return items, None
    items = []
    for offset, line in enumerate(body_lines):
        if heading_of(line) is not None or not line.strip():
            continue
        match = BULLET.match(line)
        if match:
            items.append(BOX.sub("", match.group("text")).strip())
            continue
        if not items:
            return [], (start + 2 + offset, line.strip())
        items[-1] = items[-1] + " " + line.strip()
    return items, None


def plain_text(body):
    """A ticket description as text: a plain string is its author's own text.

    The tracker's text form (`tracker_text`) escapes a **plain** line that begins
    with one of its marks, so that a line the author typed as `## Acceptance` and
    a line a quote or a code block carried cannot be confused. A reader of the
    description undoes that one escape: the mark is the author's, and the heading,
    the bullet and the fence are what the ticket's words are. ADF is flattened by
    `jira_plan.text_of`, which escapes nothing.
    """
    if isinstance(body, str):
        return "\n".join(_unescape(line) for line in body.split("\n"))
    if isinstance(body, (dict, list)):
        return jira_plan.text_of(body)
    return ""


def _unescape(line):
    """A line the text form escaped, as its author typed it (`\\## X` -> `## X`)."""
    if line.startswith("\\") and line[1:].startswith(ESCAPED_MARKS):
        return line[1:]
    return line


def canonical_text(text):
    """One text, one hash: LF line endings, no trailing blanks, no empty edges."""
    if not isinstance(text, str):
        return ""
    out = text.replace("\r\n", "\n").replace("\r", "\n")
    if out.startswith("\ufeff"):
        out = out[1:]
    lines = [line.rstrip() for line in out.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    return "\n".join(lines)


def acceptance_section(body):
    """The ticket's acceptance text: the lines under its acceptance heading."""
    text = canonical_text(plain_text(body))
    lines = text.split("\n") if text else []
    start = None
    for index, line in enumerate(lines):
        if ACCEPTANCE_HEADING.match(line):
            start = index + 1
            break
    if start is None:
        return ""
    out = []
    for line in lines[start:]:
        if NEXT_HEADING.match(line):
            break
        out.append(line)
    return canonical_text("\n".join(out))


def acceptance_items(section):
    """The items of one acceptance section, in the order the ticket states them."""
    lines = canonical_text(section).split("\n") if canonical_text(section) else []
    bullets = []
    for line in lines:
        match = BULLET.match(line)
        if match:
            bullets.append(match.group("text"))
    if bullets:
        return bullets
    return [line.strip() for line in lines if line.strip()]


def acceptance_text(body, verbatim=None, allow_whole_text=False):
    """The text the record's `acceptance_text_hash` covers (C2).

    The ticket's own acceptance section — the raw section, so a text edited
    inside it changes the record's hash — and the owner's rule appended when the
    ticket's text does not carry it: AUT-7 makes the rule the acceptance text of
    its ticket, and a record that left it out would hash text the owner never
    gave. A ticket with no heading and its ruling's allowance takes the whole
    text as its item.
    """
    parsed = parse_acceptance(body, allow_whole_text)
    section = parsed.get("section") or ""
    rule = canonical_text(verbatim)
    if not rule:
        return section
    if rule in (parsed.get("items") or ()) or rule == section:
        return section
    return canonical_text(section + "\n" + rule) if section else rule


# ---------------------------------------------------------------------------
# The values.
# ---------------------------------------------------------------------------

class Issued:
    """What one issue call read, bound and wrote."""

    __slots__ = ("ticket_key", "record", "items", "verdict", "verbatim_item",
                 "findings", "residual", "notes", "counts")

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values.get(name))

    def as_dict(self):
        return {
            "ticket": self.ticket_key,
            "record_hash": self.record.record_hash if self.record else None,
            "landed_commit": self.record.landed_commit if self.record else None,
            "acceptance_text_hash": (self.record.acceptance_text_hash
                                     if self.record else None),
            "verdict_id": self.record.verdict_id if self.record else None,
            "waiver_ids": list(self.record.waiver_ids or ())
            if self.record else [],
            "verbatim_item": self.verbatim_item,
            "items": [dict(one) for one in self.items or ()],
            "counts": dict(self.counts or {}),
            "notes": list(self.notes or ()),
        }


def _residual_answer(answer):
    """(ok, rows, counts) from a residual source's answer, in any of its shapes.

    A reading (`closure_store.Reading`), a mapping with `ok`/`rows`/`counts`, or
    a plain sequence of rows. A sequence says nothing about what was *not* read,
    so its counts are its own rows and `ok` is True — the source is the one that
    counts found/read/failed (CTL-2), and this reader never invents the numbers.
    """
    if answer is None:
        return False, (), {"found": 0, "read": 0, "failed": 1}
    if isinstance(answer, dict):
        rows = tuple(answer.get("rows") or ())
        counts = dict(answer.get("counts") or {"found": len(rows),
                                               "read": len(rows), "failed": 0})
        ok = bool(answer.get("ok", answer.get("code") is None))
        return ok, rows, counts
    if hasattr(answer, "ok") and hasattr(answer, "rows"):
        counts = dict(getattr(answer, "counts", None)
                      or {"found": len(answer.rows), "read": len(answer.rows),
                          "failed": 0})
        return bool(answer.ok), tuple(answer.rows), counts
    try:
        rows = tuple(answer)
    except TypeError:
        return False, (), {"found": 0, "read": 0, "failed": 1}
    return True, rows, {"found": len(rows), "read": len(rows), "failed": 0}


def _field(row, name):
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _owned(conn, row, ticket):
    """A row is settled when it names another open ticket (CLO-3, r31).

    One rule, P03's own (`closure_residual.owned_by`): the owner is a ticket the
    store holds, is not the closing ticket and is not DONE. A bare `owned` flag,
    the closing ticket itself, "TBD" or a ticket already DONE owns nothing.
    """
    owner = _field(row, "owner_ticket")
    if not (isinstance(owner, str) and owner.strip()):
        owner = _field(row, "owner")
    return closure_residual.owned_by(conn, owner, ticket)


def _describe(row):
    if isinstance(row, dict):
        return row.get("what") or row.get("summary") or row.get("id") or "?"
    return (getattr(row, "summary", None) or getattr(row, "finding_id", None)
            or getattr(row, "what", None) or "?")


# ---------------------------------------------------------------------------
# The one comparison: is this record still the record for this ticket?
# ---------------------------------------------------------------------------

def is_current(record, body, verdict, rule=None, allow_whole_text=False,
               *, conn):
    """(True, "") or (False, why): the three hashes CLO-1 R24 names, re-read.

    `body` is the ticket's text as the tracker holds it now, `verdict` the
    answer of `closure_verdict.assess` for the record's verdict id (or None) and
    `rule` the owner's verbatim words the record was issued with. A changed
    acceptance text, another verdict and a verdict that no longer - or never -
    closed each make this record not the record for this ticket.

    `conn` is the store, when the caller has one: each item's receipt is then
    asked the question `item_receipts.receipt_state` asks — does its
    `artifact_hash` still name the item's present Proof? A Proof edited after the
    record makes it not current, with the same way out `_bind` gives. Without the
    store only the text and the verdict are re-read (stated, not assumed).
    """
    if record is None:
        return False, "no record"
    if conn is None:
        raise ValueError("is_current needs the store (conn=): a record is not "
                         "current on a Proof nobody re-read")
    wanted = record.acceptance_text_hash
    given = closure_store.item_text_hash(
        acceptance_text(body, rule, allow_whole_text=allow_whole_text))
    if wanted != given:
        return False, ("the acceptance text changed: the record is for %s"
                       % wanted)
    # the Proof each item was bound to, re-read from the ticket's own text: a
    # Proof edited after the record makes it not the record for this ticket, the
    # same question _bind asks before it issues one
    import item_receipts
    entries, _why = item_receipts.items_of(body, rule)
    proof = item_receipts.proof_of(body)
    by_text = {canonical_text(one["text"]): one for one in entries or ()}
    for item in getattr(record, "items", ()) or ():
        def field(name, default=""):
            if isinstance(item, dict):
                return item.get(name, default)
            return getattr(item, name, default)
        text_hash = field("text_hash")
        found = None
        for key, one in by_text.items():
            if closure_store.item_text_hash(one["text"]) == text_hash:
                found = one
                break
        if found is None:
            return False, ("the record binds an item the ticket no longer states "
                           "(%s)" % (field("item", "?"),))
        try:
            row = conn.execute("SELECT origin, artifact_hash FROM receipts "
                               "WHERE id=?", (field("receipt_id"),)).fetchone()
        except sqlite3.Error as exc:
            return False, ("the receipts cannot be read (%s), so the record is "
                           "not current" % (type(exc).__name__,))
        if row is None:
            return False, ("the record binds receipt %r that the store no "
                           "longer holds: not current"
                           % (field("receipt_id"),))
        if str(row["origin"]) != "code_host_run":
            continue
        nodes = item_receipts.nodes_for(found, proof)
        if str(row["artifact_hash"]) != item_receipts.proof_hash(nodes):
            return False, (item_receipts.PROOF_CHANGED_TEXT % (found["text"],))
    if record.verdict_id:
        if verdict is None:
            return False, "the verdict %s was not read" % record.verdict_id
        if not verdict.usable:
            return False, ("the verdict %s no longer closes: %s"
                           % (record.verdict_id, ", ".join(verdict.codes)))
    elif not tuple(record.waiver_ids or ()):
        return False, "the record names no verdict and no waiver (AB-1)"
    return True, ""


# ---------------------------------------------------------------------------
# The record.
# ---------------------------------------------------------------------------

class ClosureRecord:
    """One record per ticket, issued from the tracker's text and the stores."""

    def __init__(self, ledger, adapter, register, *, receipts=None,
                 definitional=None, store=None, now=None):
        if ledger is None or not hasattr(ledger, "connection"):
            raise RecordRefused("start", ifc.ARGUMENT_MISSING,
                                "a closure record is built on the ledger")
        if adapter is None or not hasattr(adapter, "read_ticket"):
            raise RecordRefused("start", ifc.ARGUMENT_MISSING,
                                "a tracker adapter is required: the acceptance "
                                "items are the ticket's own text")
        if register is None or not hasattr(register, "connection"):
            raise RecordRefused("start", ifc.ARGUMENT_MISSING,
                                "the ruling register is required: the owner's "
                                "rule is the register's own (AUT-7)")
        self._ledger = ledger
        self._conn = ledger.connection()
        self._adapter = adapter
        self._register = register
        self._store = store or closure_store.ClosureStore(ledger)
        self._receipts = receipts or receipts_module.ReceiptStore(ledger)
        self._definitional = definitional or definitional_module.Definitional(
            register)
        self._now = now or _now

    # -- reads -------------------------------------------------------------
    def current(self, ticket):
        """The ticket's current record, or None; an unreadable one refuses."""
        _text("current", "ticket", ticket, required=True)
        return self._store.current(self._conn, ticket)

    def reading(self, ticket):
        """The whole read, with its found/read/failed counts (CTL-2)."""
        _text("reading", "ticket", ticket, required=True)
        return self._store.read_record(self._conn, ticket)

    def ticket_text(self, ticket):
        """The ticket's description as the tracker holds it now."""
        _text("ticket_text", "ticket", ticket, required=True)
        return self._adapter.read_ticket(ticket).body

    def verbatim_rule(self, ruling_id):
        """The owner's words, and the owner source they came with (AUT-2)."""
        _text("verbatim_rule", "ruling_id", ruling_id, required=True)
        words = self._definitional.acceptance_text(ruling_id)
        source = self._ruling_source(ruling_id)
        if source is None:
            raise RecordRefused(
                "verbatim_rule", VERBATIM_NOT_OWNER,
                "ruling %r carries the owner's words but no owner source in the "
                "register: the words of a relayed or harness ruling approve "
                "nothing (AUT-2)" % (ruling_id,))
        return canonical_text(words), source

    def _ruling_source(self, ruling_id):
        """(source_id) of the owner's own ruling row, or None."""
        try:
            row = self._conn.execute(
                "SELECT source_id, author_kind FROM rulings WHERE id=?",
                (ruling_id,)).fetchone()
        except sqlite3.Error as exc:
            raise RecordRefused("verbatim_rule", RECEIPTS_UNREADABLE,
                                "the register's rulings cannot be read: %s: %s"
                                % (type(exc).__name__, exc)) from None
        if row is None or row["author_kind"] != "owner":
            return None
        return row["source_id"]

    # -- the issue ---------------------------------------------------------
    def issue(self, ticket, landed_commit, landed_tree, ruling_id, *,
              sprint=None, verdict_id=None, residual=None, evidence=None,
              allow_whole_text=False,
              at=""):
        """Issue the ticket's closure record, or refuse and write nothing."""
        _text("issue", "ticket", ticket, required=True)
        _text("issue", "landed_commit", landed_commit, required=True,
              )
        if ruling_id is not owner_rule.NONE:
            _text("issue", "ruling_id", ruling_id, required=True)
        if landed_tree is None or (isinstance(landed_tree, str)
                                   and not landed_tree.strip()):
            raise RecordRefused(
                "issue", LANDED_TREE_MISSING,
                "the receipts bind at the landed tree; a record without it binds "
                "nothing (CLO-1)")
        _text("issue", "landed_tree", landed_tree, required=True)
        note = _evidence(evidence)

        body = self.ticket_text(ticket)
        if ruling_id is owner_rule.NONE:
            rule, source = "", ""
        else:
            rule, source = self.verbatim_rule(ruling_id)
        parsed = parse_acceptance(body, allow_whole_text)
        if not parsed["ok"]:
            raise RecordRefused("issue", parsed["code"], parsed["detail"])
        section = parsed["section"]
        if not rule:
            items = list(parsed["items"])
        else:
            items = [one for one in parsed["items"] if one != rule]
            if rule not in parsed["items"]:
                items = [rule] + items
            else:
                items = parsed["items"]
        verbatim_item = VERBATIM_ITEM

        text = acceptance_text(body, rule, allow_whole_text=allow_whole_text)
        verdict = self._verdict(sprint=sprint, verdict_id=verdict_id)
        waivers = [one.waiver for one in verdict.items if one.waiver]
        bound = self._bind(ticket, items, landed_tree, verbatim_item, rule)

        entries = []
        for number, text_one in enumerate(items, 1):
            item_id = "A%d" % number
            if rule and text_one == rule:
                item_id = VERBATIM_ITEM
            receipt_id, observed = bound[text_one]
            entries.append({"item": item_id, "text": text_one,
                            "receipt_id": receipt_id, "observed": observed})
        notes = []
        if note is not None:
            notes.append(note)

        values = {
            "ticket_key": ticket,
            "acceptance_text_hash": closure_store.item_text_hash(text),
            "landed_commit": landed_commit, "verdict_id": verdict.verdict_id,
            "waiver_ids": list(waivers),
            "source_id": source,
            "serial": self._store.serial(self._conn, ticket),
            "items": [{"item": entry["item"],
                       "text_hash": closure_store.item_text_hash(entry["text"]),
                       "receipt_id": entry["receipt_id"],
                       "observed": entry["observed"]}
                      for entry in entries],
        }
        wanted = closure_store.record_hash(values)
        current = self._store.current(self._conn, ticket)
        if current is not None and current.record_hash == wanted:
            # one record per ticket and artefact: the same record asked for
            # again is read back, not appended a second time
            return Issued(
                ticket_key=ticket, record=current,
                items=tuple({"item": entry["item"], "text": entry["text"],
                             "text_hash": closure_store.item_text_hash(
                                 entry["text"]),
                             "receipt_id": entry["receipt_id"]}
                            for entry in entries),
                verdict=verdict, verbatim_item=verbatim_item,
                findings=self._findings(ticket),
                residual=self._residuals(ticket, residual),
                notes=tuple(notes),
                counts={"found": len(items), "read": len(entries),
                        "failed": 0})

        # the findings, the residuals and the write are one unit: what the record
        # closes on is read where the record is written, not a moment earlier
        with self._ledger.unit(self._conn):
            findings = self._findings(ticket)
            residuals = self._residuals(ticket, residual)
            expected = self._store.revision(self._conn, ticket)
            record = self._store.issue_record(
                self._conn, ticket, text, landed_commit, expected,
                verdict_id=verdict.verdict_id, waiver_ids=tuple(waivers),
                items=tuple(entries), issued_by="governor", source_id=source,
                at=at or self._now())
        return Issued(
            ticket_key=ticket, record=record,
            items=tuple({"item": entry["item"], "text": entry["text"],
                         "text_hash": closure_store.item_text_hash(entry["text"]),
                         "receipt_id": entry["receipt_id"]}
                        for entry in entries),
            verdict=verdict, verbatim_item=verbatim_item,
            findings=findings, residual=residuals, notes=tuple(notes),
            counts={"found": len(items), "read": len(entries), "failed": 0})

    def _verdict(self, *, sprint, verdict_id):
        """The verdict, through the one reader (AB-1, F4 as corrected)."""
        if bool(sprint) == bool(verdict_id):
            raise RecordRefused(
                "issue", VERDICT_NOT_USABLE,
                "name exactly one of the sprint and the verdict id: a record "
                "carries the verdict it was issued for (AB-1)")
        try:
            answer = (closure_verdict.assess(self._conn, verdict_id)
                      if verdict_id
                      else closure_verdict.assess_sprint(self._conn, sprint))
        except closure_verdict.VerdictRefused as exc:
            raise RecordRefused(
                "issue", VERDICT_NOT_USABLE,
                "%s: %s" % (exc.code, exc.detail)) from None
        if not answer.usable:
            raise RecordRefused(
                "issue", VERDICT_NOT_USABLE,
                "verdict %r does not close for this ticket: %s"
                % (answer.verdict_id,
                   "; ".join(detail for _code, detail in answer.reasons)
                   or "no verdict"), counts=answer.counts)
        return answer

    def _bind(self, ticket, items, landed_tree, verbatim_item, rule):
        """One passed receipt per item, at the landed tree, verified by the store."""
        rows, failed = self._receipt_rows(ticket)
        counts = {"found": len(rows) + failed, "read": len(rows),
                  "failed": failed}
        if failed:
            raise RecordRefused(
                "issue", RECEIPTS_UNREADABLE,
                "the receipts of ticket %r cannot all be read; a record that "
                "cannot tell which receipt it binds stays unissued (CTL-2)"
                % (ticket,), counts=counts)
        by_item = {}
        for row in rows:
            key = canonical_text(row["acceptance_item"])
            by_item.setdefault(key, []).append(row)
        # The present Proof, through item_receipts' own functions: a receipt made
        # for another Proof binds nothing. `_receipt_rows` selects passed rows by
        # (text, tree); the artifact hash is what ties one to the Proof it was
        # issued for, and the refusal says the way out.
        import item_receipts
        body = self.ticket_text(ticket)
        entries, _why = item_receipts.items_of(body, rule)
        proof = item_receipts.proof_of(body)
        by_text = {canonical_text(one["text"]): one for one in entries or ()}
        bound = {}
        unbound = []
        for text_one in items:
            candidates = by_item.get(canonical_text(text_one)) or []
            entry = by_text.get(canonical_text(text_one))
            nodes = item_receipts.nodes_for(entry, proof) if entry else None
            chosen = None
            for row in candidates:
                if row["tree_hash"] != landed_tree:
                    continue
                try:
                    receipt = self._receipts.validate(row["id"], landed_tree)
                except ifc.InterfaceRefused as exc:
                    raise RecordRefused(
                        "issue", RECEIPTS_UNREADABLE,
                        "receipt %r does not verify (%s), so nothing it says is "
                        "evidence" % (row["id"], exc.code), counts=counts) \
                        from None
                if row["origin"] == "code_host_run" and \
                        row["artifact_hash"] != item_receipts.proof_hash(nodes):
                    raise RecordRefused(
                        "issue", PROOF_CHANGED,
                        item_receipts.PROOF_CHANGED_TEXT % (text_one,),
                        counts=counts)
                chosen = receipt
                break
            if chosen is None:
                unbound.append(text_one)
                continue
            bound[text_one] = (chosen.receipt_id, chosen.artifact_hash)
        if unbound:
            raise RecordRefused(
                "issue", ITEM_UNBOUND,
                "no passed receipt at the landed tree carries %s: %s"
                % ("the owner's rule" if rule and rule in unbound
                   else "the item", "; ".join(repr(one) for one in unbound[:3])),
                counts=counts)
        return bound

    def _receipt_rows(self, ticket):
        """The ticket's receipts as rows, and a count of the ones not decodable."""
        try:
            rows = self._conn.execute(
                "SELECT id, acceptance_item, tree_hash, terminal_status, "
                "artifact_hash, origin FROM receipts WHERE ticket_key=? AND "
                "terminal_status='passed' ORDER BY id", (ticket,)).fetchall()
        except sqlite3.Error as exc:
            raise RecordRefused("issue", RECEIPTS_UNREADABLE,
                                "the receipts cannot be read: %s: %s"
                                % (type(exc).__name__, exc)) from None
        good, failed = [], 0
        for row in rows:
            item = row["acceptance_item"]
            if not isinstance(item, str) or not item.strip():
                failed += 1
                continue
            good.append(row)
        return good, failed

    def _findings(self, ticket):
        """The ticket's open findings; one with no owner refuses (CLO-3)."""
        reading = self._store.findings(self._conn, ticket)
        if not reading.ok:
            raise RecordRefused(
                "issue", FINDINGS_UNREADABLE,
                "the findings of ticket %r cannot be read (%s); an unreadable "
                "store never reads as no findings" % (ticket, reading.code),
                counts=reading.counts)
        opened = [one for one in reading.rows if one.open]
        # r35: a council finding needs no owner (it is listed, not held)
        unowned = [one for one in opened
                   if one.source != "council"
                   and not _owned(self._conn, one, ticket)]
        if unowned:
            raise RecordRefused(
                "issue", RESIDUAL_UNOWNED,
                "open finding(s) with no owning ticket hold %r: %s"
                % (ticket, [one.finding_id for one in unowned]),
                counts=reading.counts)
        return {"counts": reading.counts, "open": len(opened)}

    def _residuals(self, ticket, residual):
        """The residual set from its own source; never the closer's list (CLO-3)."""
        if residual is None or not callable(residual):
            raise RecordRefused(
                "issue", RESIDUAL_NOT_GIVEN,
                "the residual set is read from the store's own residual source "
                "(P03); without it a record would close on a list the closer "
                "made (CLO-3)")
        try:
            answer = residual(self._conn, ticket)
        except ifc.InterfaceRefused as exc:
            raise RecordRefused(
                "issue", RESIDUAL_UNREADABLE,
                "the residual source refused: %s: %s" % (exc.code, exc.detail)) \
                from None
        ok, rows, counts = _residual_answer(answer)
        if not ok:
            raise RecordRefused(
                "issue", RESIDUAL_UNREADABLE,
                "the residual set could not be read; a failed read is not an "
                "empty one (CTL-2)", counts=counts)
        unowned = [row for row in rows if not _owned(self._conn, row, ticket)]
        if unowned:
            raise RecordRefused(
                "issue", RESIDUAL_UNOWNED,
                "residual(s) with no open owning ticket hold %r: %s (an owner is "
                "another ticket this project's store holds and is not DONE; a "
                "ticket of another project or tracker is not an owner here)"
                % (ticket, [_describe(row) for row in unowned[:3]]),
                counts=counts)
        return {"counts": counts, "rows": len(rows)}

    # -- the field ---------------------------------------------------------
    def publish(self, record, writer, adapter, intent_key=None):
        """Carry the record hash to the tracker field, over the version it read.

        LED-4's one path and PLN-4's version: `read_field` gives the version, the
        gated adapter writes the value over it (nothing is written if it moved),
        and the reply is settled by the writer's own lookup — the current value
        ours is `LANDED`, a value somebody else holds with our note on the ticket
        is `LANDED AND OVERWRITTEN`, which is **not ours** and is refused with
        its name. A lost reply is re-read, never re-sent; and a second call under
        the same key stands on the version the first attempt read, because a
        write is not re-based by reading again. The kind is `field_write`, whose
        table row wants `Found(kind="field")` and no listing; `body` is the value
        alone, never the value with a key line, and the adapter posts the note
        the interface asks for.
        """
        if record is None or not getattr(record, "record_hash", None):
            raise RecordRefused("publish", ifc.ARGUMENT_MISSING,
                                "a current record with its hash is required")
        if writer is None or not hasattr(writer, "send"):
            raise RecordRefused("publish", ifc.ARGUMENT_MISSING,
                                "a RemoteWriter is required: a field write is a "
                                "keyed remote write")
        if adapter is None or not hasattr(adapter, "set_field"):
            raise RecordRefused("publish", ifc.ADAPTER_UNKNOWN,
                                "the adapter carries no field write")
        key = intent_key or "%sfield:%s:%s" % (KEY_PREFIX, record.ticket_key,
                                               record.record_hash[:12])
        _text("publish", "intent_key", key, required=True)
        value = record.record_hash
        stored = writer.intent(key[len(KEY_PREFIX):]
                               if key.startswith(KEY_PREFIX) else key)
        if stored is not None and stored.expected_version is not None:
            # the same key again: the version of the first attempt, never a fresh
            # read (the writer refuses a re-based key, and rightly)
            version = stored.expected_version
        else:
            try:
                version = adapter.read_field(record.ticket_key, FIELD).version
            except ifc.InterfaceRefused as exc:
                raise RecordRefused(
                    "publish", exc.code,
                    "the field's version was not read (%s): a write over an "
                    "unknown version can destroy another's value" % exc.code) \
                    from None
        try:
            out = writer.send(
                adapter,
                lambda gated, intent: gated.set_field(
                    record.ticket_key, FIELD, value, version, intent),
                kind="field_write", target=record.ticket_key, body=value,
                key=key, ticket_key=record.ticket_key,
                expected_version=version)
        except ifc.InterfaceRefused as exc:
            raise RecordRefused("publish", exc.code, exc.detail) from None
        if out.intent.state != "CONFIRMED":
            raise RecordRefused(
                "publish", RECORD_UNPUBLISHED,
                "the field write is %s, not confirmed: %s"
                % (out.intent.state, out.why))
        if out.result is not None and out.result.read_back == "overwritten":
            raise RecordRefused(
                "publish", FIELD_OVERWRITTEN,
                "the field %r no longer holds %r: it was overwritten after the "
                "write, so the value there is not ours (PLN-A seam, field_write)"
                % (FIELD, value))
        return {"ticket": record.ticket_key, "field": FIELD, "value": value,
                "expected_version": version, "intent_key": key,
                "sent": out.sent,
                "remote_id": out.result.remote_id if out.result else None}


def _evidence(value):
    """The captured message beside the ruling: evidence, never the approval."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RecordRefused("issue", ifc.ARGUMENT_MISSING,
                            "evidence is one owner-input record")
    message_id = value.get("message_id")
    attribution = value.get("attribution")
    if not isinstance(message_id, str) or not message_id.strip():
        raise RecordRefused("issue", ifc.ARGUMENT_MISSING,
                            "evidence carries its message id")
    if attribution not in schema.ATTRIBUTIONS:
        raise RecordRefused("issue", ifc.ARGUMENT_MISSING,
                            "evidence carries an attribution %s"
                            % list(schema.ATTRIBUTIONS))
    if attribution == "owner":
        return "the captured message %s travels beside the ruling as evidence" \
            % message_id
    return ("the captured message %s is %s-attributed and is reported, never "
            "counted as the owner's (AUT-2)" % (message_id, attribution))


# ---------------------------------------------------------------------------
# The shipped check (CTL-1): one scene, a real store, the real path.
# ---------------------------------------------------------------------------

SCENE_NOW = "2026-12-24T10:00:00"
SCENE_TICKET = "PROJ-7"
SCENE_RULING = "RU-VERBATIM-1"
SCENE_SOURCE = "jira:comment:1001"
SCENE_TREE = "7" * 40
SCENE_COMMIT = "3" * 40
SCENE_MANIFEST = "m" * 64
SCENE_RULE = "every ticket shows its own acceptance text verbatim"


def scene_residual(rows):
    """The scene's residual source: the same shape P03's reader answers with."""
    found = list(rows or ())

    def read(conn, ticket):
        return {"ok": True, "rows": [one for one in found
                                     if one.get("ticket") in (None, ticket)],
                "counts": {"found": len(found), "read": len(found),
                           "failed": 0}}

    return read


def scene_world(scene, path=None):
    """A real control.db, register, stores and adapter from one JSON scene.

    `path` is the store to build on (an empty migrated `control.db`, which a
    caller may copy from a template); a fresh one is made when it is omitted.
    """
    import tempfile

    import jira_adapter
    import selftest_gate

    if path is None:
        root = tempfile.mkdtemp(prefix="bvh-s6-p05-scene-")
        path = Path(root) / "control.db"
    path = Path(path)
    conn = schema.open_control(path, create=True)
    schema.set_incidents_source(conn, "control.db")
    conn.commit()
    ledger = ledger_module.Ledger(conn=conn)
    register = grant_register.AuthorityRegister(ledger)
    # the fixture's own writes are one transaction: it is a fixture, and every
    # store call below nests as a savepoint inside it (the product's writes are
    # each their own unit, which these stores already enforce on their own)
    conn.execute("BEGIN IMMEDIATE")
    try:
        world = _build(conn, ledger, register, scene, path)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return world


def _scene_shape(call, name, value, kind, *, required_fields=()):
    """One scene field's shape, refused by name instead of crashing on it."""
    if value is None:
        return None
    if kind is dict and not isinstance(value, dict):
        raise RecordRefused(call, ifc.REQUEST_INVALID,
                            "the scene's %s is an object, not %r"
                            % (name, type(value).__name__))
    if kind is list and not isinstance(value, list):
        raise RecordRefused(call, ifc.REQUEST_INVALID,
                            "the scene's %s is a list, not %r"
                            % (name, type(value).__name__))
    if kind is list and required_fields:
        for number, one in enumerate(value, 1):
            if not isinstance(one, dict):
                raise RecordRefused(
                    call, ifc.REQUEST_INVALID,
                    "the scene's %s[%d] is an object, not %r"
                    % (name, number, type(one).__name__))
            missing = [field for field in required_fields
                       if not isinstance(one.get(field), str)
                       or not one.get(field).strip()]
            if missing:
                raise RecordRefused(
                    call, ifc.REQUEST_INVALID,
                    "the scene's %s[%d] has no %s (a non-empty string each)"
                    % (name, number, missing))
    return value


def _build(conn, ledger, register, scene, path):
    import jira_adapter
    import selftest_gate

    if not isinstance(scene, dict):
        raise RecordRefused("scene", ifc.REQUEST_INVALID,
                            "a scene is an object, not %r"
                            % type(scene).__name__)
    _scene_shape("scene", "tickets", scene.get("tickets"), dict)
    _scene_shape("scene", "ruling", scene.get("ruling"), dict)
    _scene_shape("scene", "findings", scene.get("findings"), list,
                 required_fields=("id",))
    _scene_shape("scene", "receipts", scene.get("receipts"), list,
                 required_fields=("id", "acceptance_item"))
    _scene_shape("scene", "verdict", scene.get("verdict"), dict)
    tickets = scene.get("tickets") or {SCENE_TICKET: {}}
    for key, row in tickets.items():
        row = row or {}
        conn.execute(
            "INSERT INTO tickets(key, title, state, opened_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?)",
            (key, row.get("title") or key, row.get("state") or "INTEGRATE",
             SCENE_NOW, SCENE_NOW))
    rule = scene.get("ruling") or {}
    ruling_id = rule.get("id") or SCENE_RULING
    register.record_ruling(ifc.Ruling(
        ruling_id=ruling_id, kind="owner_rule",
        text=rule.get("owner_verbatim") or SCENE_RULE, text_hash="",
        source_id=rule.get("source_id") or SCENE_SOURCE,
        author_kind=rule.get("author_kind") or "owner"))
    register.record_definitional(ifc.DefinitionalRuling(
        ruling_id=ruling_id, question="what does the acceptance text mean",
        owner_verbatim=rule.get("owner_verbatim") or SCENE_RULE,
        candidates=("as written", "as summarised"),
        measurement_script="scripts/measure_example.py",
        measurement_script_sha256="0" * 64,
        measurement_script_commit=SCENE_COMMIT))
    receipts = receipts_module.ReceiptStore(ledger)
    for row in scene.get("receipts") or ():
        tree = row.get("tree") or SCENE_TREE
        receipts.issue(ifc.Receipt(
            receipt_id=row["id"], ticket_key=row.get("ticket") or SCENE_TICKET,
            acceptance_item=row["acceptance_item"], assignment_id="A-1",
            provider_kind=row.get("provider_kind") or "command",
            provider_id=row.get("provider_id") or "command-1",
            origin=row.get("origin") or "trusted_command",
            input_hash=row.get("input_hash") or "in",
            artifact_hash=row.get("artifact_hash") or "art-" + row["id"],
            tree_hash=tree, observed_tree_hash=tree,
            terminal_status=row.get("status") or "passed", verified_tree=tree,
            issued_by="governor", issued_at=SCENE_NOW))
    verdict = scene.get("verdict")
    if verdict:
        _scene_verdict(ledger, verdict)
    store = closure_store.ClosureStore(ledger)
    for row in scene.get("findings") or ():
        store.record_finding(conn, row["id"], row.get("ticket") or SCENE_TICKET,
                             row.get("source") or "review",
                             row.get("summary") or "a finding",
                             owner_ticket=row.get("owner"))
    saved = os.environ.get(selftest_gate.ENV)
    os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
    try:
        description = scene.get("description")
        if description is None:
            description = scene.get("text") or ""
        transport = jira_adapter.SceneTransport(
            {"key": SCENE_TICKET, "state": "INTEGRATE", "revision": 3,
             "description": description})
        adapter = jira_adapter.JiraTrackerAdapter(transport=transport)
    finally:
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved
    record = ClosureRecord(ledger, adapter, register, receipts=receipts,
                           store=store)
    return {"conn": conn, "ledger": ledger, "register": register,
            "receipts": receipts, "store": store, "adapter": adapter,
            "record": record, "ruling_id": ruling_id, "path": path,
            "description": description}


def _scene_verdict(ledger, verdict):
    """The runs and the verdict of one scene, through the real writer."""
    tree_a = verdict.get("a_tree") or "a" * 40
    tree_b = verdict.get("b_tree") or "b" * 40
    manifest = verdict.get("manifest") or SCENE_MANIFEST
    conn = ledger.connection()
    ledger.record_ab_run(conn, "SCENE-A", "A", tree_a, manifest, sprint="s2",
                         status="complete", at=SCENE_NOW)
    ledger.record_ab_run(conn, "SCENE-B", "B", tree_b, manifest, sprint="s2",
                         status="complete", at=SCENE_NOW)
    if verdict.get("verdict") in ("PASS", "NO OUTPUT CHANGE"):
        ledger.record_ab_run(conn, "SCENE-A2", "A", tree_a, manifest,
                             sprint="s2", status="complete", at=SCENE_NOW)
    paths = verdict.get("paths") or ["pkg/a.py"]
    items = verdict.get("items") or [[path, "same"] for path in paths]
    ledger.record_verdict(
        conn, verdict_id=verdict.get("id") or "SCENE-V", sprint="s2",
        a_run="SCENE-A", a_tree_sha=tree_a,
        verdict=verdict.get("verdict") or "PASS", compared_paths=paths,
        b_run="SCENE-B", b_tree_sha=tree_b,
        a_repeat_run="SCENE-A2"
        if verdict.get("verdict") in ("PASS", "NO OUTPUT CHANGE") else None,
        planted_checked=1, declared_changes=verdict.get("declared") or [],
        items=[("I-%d" % number, path, result)
               for number, (path, result) in enumerate(items, 1)],
        waivers=[tuple(one) for one in verdict.get("waivers") or ()],
        at=SCENE_NOW)


def run_scene(scene):
    """Run one scene through the shipped path; return what it answered."""
    world = scene_world(scene)
    try:
        case = scene.get("case") or "issue"
        if case == "read":
            record = world["record"].current(scene.get("ticket") or SCENE_TICKET)
            return {"case": case,
                    "record_hash": record.record_hash if record else None}
        if case == "issue":
            issued = world["record"].issue(
                scene.get("ticket") or SCENE_TICKET,
                scene.get("landed_commit") or SCENE_COMMIT,
                scene.get("landed_tree") or SCENE_TREE,
                world["ruling_id"],
                sprint=scene.get("sprint") or "s2",
                verdict_id=scene.get("verdict_id"),
                residual=scene_residual(scene.get("residual") or ()),
                evidence=scene.get("evidence"),
                at=SCENE_NOW)
            return {"case": case, "issued": issued.as_dict()}
        raise RecordRefused("scene", ifc.ARGUMENT_MISSING,
                            "%r is not a scene case" % (case,))
    finally:
        try:
            world["conn"].close()
        except Exception:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scene", help="a JSON scene the offline check runs")
    parser.add_argument("--db", help="a control.db to read a record from")
    parser.add_argument("--ticket")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    if bool(args.scene) == bool(args.db):
        parser.error("name exactly one of --scene and --db")
    if args.db:
        if not args.ticket:
            parser.error("--db needs --ticket")
        ledger = None
        try:
            ledger = ledger_module.Ledger.open(args.db)
            store = closure_store.ClosureStore(ledger)
            reading = store.read_record(ledger.connection(), args.ticket)
        except (closure_store.ClosureRefused, ifc.InterfaceRefused,
                schema.SchemaRefused) as exc:
            print(json.dumps({"ok": False, "code": exc.code,
                              "detail": exc.detail}, indent=2, sort_keys=True))
            return 2
        finally:
            if ledger is not None:
                ledger.close()
        body = {"ok": reading.ok, "ticket": args.ticket,
                "counts": reading.counts,
                "record": reading.rows[0].as_dict() if reading.rows else None}
        if not reading.ok:
            body["code"] = reading.code
        print(json.dumps(body, indent=2, sort_keys=True))
        return 0 if reading.ok else 1
    try:
        scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"code": "scene_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    try:
        result = run_scene(scene)
    except RecordRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail,
                          "counts": exc.counts}))
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 1
    except Exception as exc:                                  # noqa: BLE001
        # a wrong shape is a refusal with a code, never a traceback; the class
        # and the message are in the detail so nothing is hidden
        print(json.dumps({"code": "scene_invalid",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
