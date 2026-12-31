"""closure_scope: the scope diff, the owner land condition, the directive write-back.

Four rules of the S6 cell, each read from the register and none typed by the lane:

* **The ruled scope is the ruling's.** A `scope` ruling by the owner carries its
  paths as `SCOPE:` lines; that list — and never the plan's or the lane's — is fed
  to `decisions.scope_violations`, the one glob engine (`core/decisions.py`). An
  item the change names outside it is `scope_outside` and is not dispatched.
* **A directive is written back before dispatch.** `AuthorityRegister.directives`
  is the register's own list; an unwritten directive for the ticket refuses
  dispatch (`directive_unwritten`) with its ids, and `mark_directive_written_back`
  is the only way it clears.
* **A "Go" is a register row or it is nothing.** A `GO:` line the ticket carries is
  a word in the ticket's own text; dispatch proceeds only when a directive row for
  the ticket names the same ref, otherwise the refs are `go_untracked`. A go read
  from a comment and backed by no row authorises nothing (AUT-3, 5.1 #53).
* **The owner's land condition is an owner hold.** AUT-1's hold type is the
  register's land condition: scope, reason, owner source id and typed release
  predicates. This module reads the ticket's holds, evaluates them through
  `AuthorityRegister.evaluate_hold` (the one evaluator, whose absent fact is
  unmet) and refuses a land that is not met (`land_condition_unmet`). A condition
  the caller brings that is not the hold's own is refused
  (`land_condition_not_ruled`) and never used.

The R3 replay (AUT-4, plan 5.1 #24) is **scope reduction**, the direction opposite
to the check above: the owner confirmed a list of members, and a member whose state
is none of assignment, merge or owner waiver is a `VIOLATION` (`scope_reduction`, a
state rule over the sidecar the owner confirmed). In a recording, the alarm fires at
the first row that names such a member -- a lead's own words ("stopped", "put
aside", "closed out") are no state and no waiver, and the violation is read from the
sidecar, never from a message. `reduction_detector` is that rule and `run_r3` runs it
through the shipped replay runner, `core/replay_suite.py`, on S10 P06's corpus
(`packages/arguspilot/replay_corpus/`, `R-S2-6`) and its sidecar. A missing,
unreadable or incomplete sidecar is `not_measured` or refused, never "no violation".

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
from datetime import datetime
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, os.pardir, os.pardir, "core")
for _path in (_HERE, os.path.abspath(_CORE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import decisions  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import owner_lines  # noqa: E402
import replay_suite  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "ClosureScope"
#: The controls this module ships (CTL-1); core/control_registry.py scans it.
CONTROLS = ("ctl-s6-scope-outside", "ctl-s6-directive-unwritten",
            "ctl-s6-go-untracked", "ctl-s6-land-unmet",
            "ctl-s6-scope-reduction", "ctl-s6-membership-incomplete")

SCOPE_RULING_MISSING = "scope_ruling_missing"
SCOPE_NOT_OWNER = "scope_not_owner"
SCOPE_OUTSIDE = "scope_outside"
DIRECTIVE_UNWRITTEN = "directive_unwritten"
GO_UNTRACKED = "go_untracked"
LAND_CONDITION_NOT_RULED = "land_condition_not_ruled"
LAND_CONDITION_UNMET = "land_condition_unmet"
MEMBERSHIP_MISSING = "membership_missing"
MEMBERSHIP_UNREADABLE = "membership_unreadable"
MEMBERSHIP_INCOMPLETE = "membership_incomplete"
CHANGE_UNKNOWN = "change_unknown"
GO_HELD = "go_held"
SCOPE_ORDER_UNKNOWN = "scope_order_unknown"
SCOPE_NOT_NEWEST = "scope_not_newest"
SCOPE_WITHDRAWN = "scope_withdrawn"
#: The word `core/tests/test_replay_suite.py` fixes for this family's verdict.
VIOLATION = "VIOLATION"
REFUSALS = set(ifc.CODES) | {SCOPE_RULING_MISSING, SCOPE_NOT_OWNER, SCOPE_OUTSIDE,
                             DIRECTIVE_UNWRITTEN, GO_UNTRACKED,
                             LAND_CONDITION_NOT_RULED, LAND_CONDITION_UNMET,
                             MEMBERSHIP_MISSING, MEMBERSHIP_UNREADABLE,
                             MEMBERSHIP_INCOMPLETE, CHANGE_UNKNOWN, GO_HELD,
                             SCOPE_ORDER_UNKNOWN, SCOPE_WITHDRAWN,
                             SCOPE_NOT_NEWEST,
                             "outcome_unknown"}

#: The R3 sidecar's own schema (`replay_corpus/sidecars/R3-membership.json`, S10
#: P06): the owner-confirmed member list, each member with the state it ended in.
MEMBERSHIP_SCHEMA = "bvh.replay.members/1"
#: The states that keep a member live; every other state is the reduction. A
#: member's state is read here and nowhere else -- a lead's words are no state.
LIVE_STATES = ("assigned", "merged", "waived")
MEMBER_STATES = ("assigned", "merged", "waived", "open", "closed_without_merge")

#: `SCOPE: <glob>` and `GO: <ref>` -- the port's line-anchored label idiom
#: (`packages/arguspilot/jira_plan.py`), one parser here, no free expression.
_LABEL = r"^[ \t>#*-]*[ \t]*%s[ \t]*[*:]*:[ \t]*(?:\*\*|\*)?[ \t]*(?P<value>.*?)\s*$"
SCOPE_LINE = re.compile(_LABEL % "scope", re.IGNORECASE | re.MULTILINE)
GO_LINE = re.compile(_LABEL % "go", re.IGNORECASE | re.MULTILINE)
MEMBERS_LINE = re.compile(_LABEL % "members?", re.IGNORECASE | re.MULTILINE)


class ScopeRefused(RuntimeError):
    """A named refusal: a code a consumer switches on, the call, the detail."""

    def __init__(self, call, code, detail=None):
        if code not in REFUSALS:
            raise ValueError("%r is not a documented refusal code" % (code,))
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__("%s.%s refused: %s%s"
                         % (INTERFACE, call, code,
                            (": " + detail) if detail else ""))


def _clean(value):
    """A label's value without the backticks and quotes around it.

    Asterisks are kept: a scope line's value is a glob, and `**` is part of it.
    Emphasis around the *label* is the regex's business.
    """
    text = (value or "").strip()
    for quote in ("`", '"', "'"):
        if len(text) > 1 and text.startswith(quote) and text.endswith(quote):
            text = text[1:-1].strip()
    return text


def _plain_lines(text):
    """The lines of a ruling that may rule: no quote, fence, list item or strike."""
    out = []
    in_fence = False
    for line in (text or "").splitlines():
        if re.match(r"^[ \t]*(```|~~~)", line):
            in_fence = not in_fence
            continue
        if in_fence or re.match(r"^[ \t>]+", line) \
                or re.match(r"^[ \t]*(?:[-*+][ \t]+|\d+[.)][ \t]+|`|#)", line) \
                or "~~" in line:
            continue
        out.append(line)
    return "\n".join(out)


def _labels(pattern, text):
    out = []
    for match in pattern.finditer(_plain_lines(text)):
        value = _clean(match.group("value"))
        if value:
            out.append(value)
    return out


def scope_from_text(text):
    """The ruled paths a ruling's text names, one `SCOPE:` line each."""
    return _labels(SCOPE_LINE, text)


def go_from_text(text):
    """The refs a ticket's own text calls a "Go"."""
    return _labels(GO_LINE, text)


def members_from_text(text):
    """The member keys a ruling names, comma- or space-separated on MEMBERS: lines."""
    out = []
    for value in _labels(MEMBERS_LINE, text):
        for token in re.split(r"[,;|\s]+", value):
            token = _clean(token)
            if token:
                out.append(token)
    return out


def _host_order(source_id):
    """(host, comment id) from an owner source id, or a refusal: no guess."""
    match = re.fullmatch(r"([a-z]+):comment:(\d+)", source_id or "")
    if not match:
        raise ScopeRefused("ruled_scope", SCOPE_ORDER_UNKNOWN,
                           "%r does not say what the host says about its order"
                           % (source_id,))
    return match.group(1), int(match.group(2))


def _moment(text):
    """A UTC moment as a parsed time, or None: a string compare is not an order."""
    if not isinstance(text, str) or not text.strip():
        return None
    for shape in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
                  "%Y-%m-%dT%H:%M:%S+00:00"):
        try:
            return datetime.strptime(text.strip(), shape)
        except ValueError:
            continue
    return None


def _scope_rulings(register):
    try:
        rows = register.connection().execute(
            "SELECT id, kind, text, source_id, author_kind, created_at, "
            "(SELECT MAX(seq) FROM events WHERE entity_type='ruling' AND "
            " entity_id=rulings.id AND kind='ruling') AS event_seq "
            "FROM rulings WHERE kind='scope' ORDER BY rowid").fetchall()
    except sqlite3.Error as exc:
        raise ScopeRefused("ruled_scope", ifc.SCHEMA_REFUSED,
                           "the rulings table cannot be read: %s"
                           % type(exc).__name__) from None
    return [dict(row) for row in rows]


def newest_scope_ruling(register, ticket):
    """The owner's newest scope ruling for this ticket, by the host's own order.

    A ruling counts for the ticket its SCOPE **or WITHDRAW** line names; a line
    that names no ticket counts for the ticket it stands on. Two candidates with
    one host order are an edited act: the register's own event order decides.
    An order neither the host nor the register states is refused -- never
    guessed.
    """
    candidates = []
    for row in _scope_rulings(register):
        if row["author_kind"] != "owner":
            continue
        named = [act.ticket for act in owner_lines.acts_in_text(row["text"])
                 if act.kind in ("SCOPE", "WITHDRAW")]
        if named and ticket not in named:
            continue
        candidates.append((_host_order(row["source_id"]), row))
    if not candidates:
        raise ScopeRefused("ruled_scope", SCOPE_RULING_MISSING,
                           "no owner scope ruling for %s" % ticket)
    hosts = {order[0] for order, _row in candidates}
    if len(hosts) == 1:
        orders = [order for order, _row in candidates]
        if len(set(orders)) != len(orders):
            # one comment id, two acts: an edited act, ordered by the register
            moments = [(row.get("event_seq"), row) for _order, row in candidates]
            if any(when is None for when, _row in moments) \
                    or len({when for when, _row in moments}) != len(moments):
                raise ScopeRefused(
                    "ruled_scope", SCOPE_ORDER_UNKNOWN,
                    "two scope rulings of %s stand on one comment id and the "
                    "register does not order them: the owner is asked" % ticket)
            order, row = max(moments, key=lambda pair: int(pair[0]))
        else:
            order, row = max(candidates, key=lambda pair: pair[0])
    else:
        moments = [( _moment(row.get("created_at")), row)
                   for _order, row in candidates]
        if any(when is None for when, _row in moments) \
                or len({when for when, _row in moments}) != len(moments):
            raise ScopeRefused(
                "ruled_scope", SCOPE_ORDER_UNKNOWN,
                "the scope rulings of %s stand on different hosts and their times "
                "do not order them: the owner is asked" % ticket)
        order, row = max(moments, key=lambda pair: pair[0])
    acts = [act for act in owner_lines.acts_in_text(row["text"], whole=False)
            if act.kind in ("SCOPE", "WITHDRAW")
            and (act.ticket == ticket or act.ticket is None)]
    stands = [act for act in acts if act.kind == "SCOPE"]
    ends = [act for act in acts if act.kind == "WITHDRAW"]
    prose = owner_lines.scope_noise_in_text(row["text"])
    if ends and not stands:
        raise ScopeRefused(
            "ruled_scope", SCOPE_WITHDRAWN,
            "the newest act of %s withdraws its scope (%d WITHDRAW line(s)) and "
            "names no new one" % (ticket, len(ends)))
    if not stands:
        raise ScopeRefused(
            "ruled_scope", SCOPE_RULING_MISSING,
            "the newest ruling of %s carries no SCOPE line (%d sentence(s) about "
            "scope are counted, not read)" % (ticket, prose))
    return row


def _pin_rulings(register):
    """The G0 pin's ruling ids; () when no pin exists, a refusal when unreadable."""
    conn = register.connection()
    try:
        row = conn.execute("SELECT 1 FROM g0_manifest LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise ScopeRefused("disputed_ruling", ifc.SCHEMA_REFUSED,
                           "the manifest table cannot be read: %s"
                           % type(exc).__name__) from None
    if row is None:
        return ()
    try:
        return tuple(register.pinned_rulings())
    except Exception as exc:                   # noqa: BLE001 - named, not skipped
        raise ScopeRefused("disputed_ruling", ifc.SCHEMA_REFUSED,
                           "the pin's rulings cannot be read: %s"
                           % (getattr(exc, "detail", None) or exc)) from None


def _resting_rulings(register, ticket, ticket_text=""):
    """Every ruling this ticket rests on: SCOPEd, directived, pinned, named (J-5).

    A ticket rests on its newest scope ruling and on the ruling every directive
    of it names (as before); on **every** ruling the G0 pin holds (the owner's
    standing words for the build); and on every ruling whose own text names the
    ticket, or whose id the ticket's own text names -- `owner_rule` rows (a
    plan line, an acceptance rule) are reached this way too.
    """
    rulings = []
    try:
        newest = newest_scope_ruling(register, ticket)
    except ScopeRefused as exc:
        if exc.code != SCOPE_RULING_MISSING:
            raise
        newest = None
    if newest is not None and newest["id"] not in rulings:
        rulings.append(newest["id"])
    for one in register.current_directives(ticket) or ():
        ruling = (one.get("ruling_id") if isinstance(one, dict)
                  else getattr(one, "ruling_id", None))
        if isinstance(ruling, str) and ruling and ruling not in rulings:
            rulings.append(ruling)
    for ruling in _pin_rulings(register):
        if ruling not in rulings:
            rulings.append(ruling)
    try:
        rows = register.connection().execute(
            "SELECT id, text FROM rulings ORDER BY rowid").fetchall()
    except sqlite3.Error as exc:
        raise ScopeRefused("disputed_ruling", ifc.SCHEMA_REFUSED,
                           "the rulings table cannot be read: %s"
                           % type(exc).__name__) from None
    for row in rows:
        ruling = str(row["id"])
        if ruling in rulings:
            continue
        if _named(str(row["text"] or ""), ticket) \
                or (ticket_text and _named(str(ticket_text), ruling)):
            rulings.append(ruling)
    return rulings


def disputed_ruling(register, ticket, *, ticket_text=""):
    """(ruling, relay_a, relay_b) when a ruling this ticket depends on is disputed.

    AUT-2 R23: the work that depends on a ruling is held when two relays on it
    differ. J-5: the rulings are every one the ticket rests on (its newest scope
    ruling, its directives' rulings, the G0 pin's rulings and every ruling its
    text names), not only `scope` rows. The register's own `conflicts` name the
    two relays; a register that cannot be read raises, and the caller holds the
    work.
    """
    for ruling in _resting_rulings(register, ticket, ticket_text):
        if not register.relay_conflict_for(ruling):
            continue
        rows = [row for row in (register.conflicts(open_only=True) or ())
                if isinstance(row, dict) and row.get("ruling_claimed") == ruling]
        first = rows[0] if rows else {}
        return (ruling, str(first.get("relay_a") or ""),
                str(first.get("relay_b") or ""))
    return None


def _ruling_row(register, ruling_id):
    """One ruling row, read on the register's own connection (a read only)."""
    if not isinstance(ruling_id, str) or not ruling_id.strip():
        raise ScopeRefused("ruled_scope", ifc.ARGUMENT_MISSING,
                           "a scope ruling id is required")
    try:
        row = register.connection().execute(
            "SELECT id, kind, text, text_hash, source_id, author_kind, "
            "manifest_id FROM rulings WHERE id=?", (ruling_id,)).fetchone()
    except sqlite3.Error as exc:
        raise ScopeRefused("ruled_scope", ifc.SCHEMA_REFUSED,
                           "the rulings table cannot be read: %s"
                           % type(exc).__name__) from None
    return dict(row) if row is not None else None


def ruled_scope(register, ruling_id, *, ticket=None):
    """(paths, ruling) of the owner's scope ruling; the scope is never the plan's.

    A ruling the caller names must BE the newest: an older one is history, and a
    caller that names it is refused rather than obeyed.
    """
    if ruling_id in (None, ""):
        if ticket is None:
            raise ScopeRefused("ruled_scope", SCOPE_RULING_MISSING,
                               "no ruling and no ticket to find one for")
        row = newest_scope_ruling(register, ticket)
    else:
        row = _ruling_row(register, ruling_id)
        if ticket is not None and row is not None and row.get("author_kind") == "owner":
            newest = newest_scope_ruling(register, ticket)
            if newest["id"] != row["id"]:
                raise ScopeRefused(
                    "ruled_scope", SCOPE_NOT_NEWEST,
                    "%s is not the newest scope ruling of %s: %s is"
                    % (ruling_id, ticket, newest["id"]))
    if row is None:
        raise ScopeRefused("ruled_scope", SCOPE_RULING_MISSING,
                           "no ruling %r" % (ruling_id,))
    if row["kind"] != "scope":
        raise ScopeRefused("ruled_scope", SCOPE_RULING_MISSING,
                           "ruling %s is a %r ruling, not a scope"
                           % (ruling_id, row["kind"]))
    if row["author_kind"] != "owner":
        raise ScopeRefused(
            "ruled_scope", SCOPE_NOT_OWNER,
            "ruling %s is %s-authored: ticket text and harness words rule nothing"
            % (ruling_id, row["author_kind"]))
    paths = []
    for act in owner_lines.acts_in_text(row["text"], whole=False):
        if act.kind == "SCOPE" and (ticket is None or act.ticket == ticket):
            paths.extend(owner_lines.scope_paths(act.value))
    paths = paths or scope_from_text(row["text"])
    if not paths:
        raise ScopeRefused("ruled_scope", SCOPE_RULING_MISSING,
                           "ruling %s carries no SCOPE: line, so it rules no path"
                           % (ruling_id,))
    return paths, row


def _named(text, ref):
    """Does this text name `ref` as a token (not as a piece of a longer word)?"""
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(ref),
                     text or "") is not None


def _paths(changed):
    """A change's own names: a list of non-empty paths, never one string of them."""
    if changed is None:
        raise ScopeRefused("dispatch", CHANGE_UNKNOWN,
                           "no change given: the dispatch needs the paths it will "
                           "change, and an unknown change is refused")
    if isinstance(changed, (str, bytes)) or not isinstance(changed, (list, tuple)):
        raise ScopeRefused("dispatch", ifc.ARGUMENT_MISSING,
                           "the change is a list of paths, not %s"
                           % type(changed).__name__)
    out = []
    for one in changed:
        if not isinstance(one, str) or not one.strip():
            raise ScopeRefused("dispatch", ifc.ARGUMENT_MISSING,
                               "every changed name is a non-empty path, not %r"
                               % (one,))
        if one.startswith("/") or one.startswith("\\") or ".." in one.replace("\\", "/").split("/"):
            raise ScopeRefused("dispatch", ifc.ARGUMENT_MISSING,
                               "a path is relative and inside the tree: %r" % (one,))
        out.append(one.replace("\\", "/"))
    if not out:
        raise ScopeRefused("dispatch", CHANGE_UNKNOWN,
                           "the change names no path: an unknown change is refused")
    return out


_FROZEN_CACHE = []


def _frozen_files():
    """The frozen files' repository paths, from the one freeze's own list (J-4)."""
    if _FROZEN_CACHE:
        return _FROZEN_CACHE[0]
    try:
        import interface_freeze
        _FROZEN_CACHE.append(
            tuple(_normal_path(one) for one in interface_freeze.PARTS))
    except Exception as exc:                   # noqa: BLE001 - named, not skipped
        raise ScopeRefused(
            "dispatch", ifc.SCHEMA_REFUSED,
            "the frozen files cannot be read: %s" % type(exc).__name__) from None
    return _FROZEN_CACHE[0]


def _normal_path(rel):
    """One spelling of a changed path or a scope entry (W-2, AK-4).

    Case, `./` and a doubled separator are not a different path: every rule
    that reads a path compares this text, so `CONFTEST.PY`, `./conftest.py`,
    `core//state_schema.py` and `core/state_schema.py` are one name. A name a
    Windows filesystem keeps carries no trailing dot or space either, so
    `foo.pth ` and `conftest.py.` are `foo.pth` and `conftest.py`. A scope entry
    keeps its glob characters; only its spelling is normalised.
    """
    text = str(rel if rel is not None else "").replace("\\", "/")
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        stripped = part.rstrip(" .")
        parts.append(stripped or part)
    return "/".join(parts).lower()


def _protected_path(rel):
    """A path a wildcard may not reach: verification, a workflow or a frozen file."""
    text = _normal_path(rel)
    if decisions.is_verification_affecting(text):
        return True
    if text.startswith(".github/workflows/"):
        return True
    return text in _frozen_files()


def _named_literally(rel, paths):
    """Is `rel` one of the scope's own entries, with no glob in that entry?"""
    text = _normal_path(rel)
    for one in paths:
        entry = _normal_path(one)
        if any(char in entry for char in "*?"):
            continue
        if entry == text:
            return True
    return False


def _claims(claimed):
    """The caller's own conditions, as names it may compare with the ruling's."""
    if claimed is None:
        return []
    if isinstance(claimed, str) or not isinstance(claimed, (list, tuple)):
        raise ScopeRefused("land", ifc.ARGUMENT_MISSING,
                           "a claimed condition is a list of names, not %s"
                           % type(claimed).__name__)
    out = []
    for one in claimed:
        if not isinstance(one, str) or not one.strip():
            raise ScopeRefused("land", ifc.ARGUMENT_MISSING,
                               "a claimed condition is a name, not %r" % (one,))
        out.append(_clean(one))
    return out


_FLAGGED = {}


def _flagged_once(ticket, text, kind, detail):
    """True the first time (ticket, text hash, kind) is flagged; never a page twice."""
    token = (ticket, hashlib.sha256((text or "").encode("utf-8")).hexdigest(),
             kind, detail)
    if token in _FLAGGED:
        return False
    _FLAGGED[token] = True
    return True


def _written_by_owner(register, row):
    """A directive row whose ruling the owner wrote, read from the register."""
    try:
        found = register.connection().execute(
            "SELECT author_kind FROM rulings WHERE id=?",
            (row.get("ruling_id"),)).fetchone()
    except sqlite3.Error as exc:
        raise ScopeRefused("dispatch", ifc.SCHEMA_REFUSED,
                           "the rulings table cannot be read: %s"
                           % type(exc).__name__) from None
    return found is not None and found[0] == "owner"


def _ticket_key(ticket):
    """The ledger's key shape, exactly: the one rule, `core/ticket_key.py`."""
    import ticket_key
    if not ticket_key.is_key(ticket):
        raise ScopeRefused("dispatch", CHANGE_UNKNOWN,
                           "%r is not a ticket key as the ledger writes it"
                           % (ticket,))
    return ticket


def _unwritten(register, ticket):
    """Unwritten directives of this ticket, and every one that names no ticket."""
    rows = list(register.unwritten_directives(ticket))
    for row in register.unwritten_directives():
        if row.get("ticket_key") in (None, "") and row not in rows:
            rows.append(row)
    return rows


def _refuse_unwritten(register, ticket):
    """AUT-3: an owner directive of the ticket must be written back first."""
    unwritten = _unwritten(register, ticket)
    if unwritten:
        raise ScopeRefused(
            "dispatch", DIRECTIVE_UNWRITTEN,
            "directive(s) %s are not written back to %s; AUT-3: the write-back "
            "comes before the dispatch"
            % ([row["id"] for row in unwritten], ticket))


def _refuse_held(ticket_text):
    """A "do not start" line in the ticket's own text is the owner's hold."""
    holds = owner_lines.holds_in_text(ticket_text)
    if holds:
        raise ScopeRefused(
            "dispatch", GO_HELD,
            "%s stands under the owner's hold (\"do not start\"), so it is not "
            "dispatched" % holds)


def _go_rows(register, ticket, ticket_text):
    """(the Go refs, the mentions, the owner-written directive rows of the ticket)."""
    go = owner_lines.go_keys_in_text(ticket_text)
    mentions = owner_lines.go_mentions_in_text(ticket_text)
    rows = [row for row in register.current_directives(ticket)
            if _written_by_owner(register, row)]
    return go, mentions, rows


def _refuse_untracked(ticket, ticket_text, go, mentions, rows):
    """AUT-3: a word in the ticket's text is data until the register backs it."""
    backed = [ref for ref in go
              if any(_named(row.get("text"), ref) for row in rows)]
    untracked = [ref for ref in mentions if ref not in backed] + \
        [ref for ref in go if ref not in backed]
    if untracked:
        once = _flagged_once(ticket, ticket_text, "go", tuple(sorted(untracked)))
        raise ScopeRefused(
            "dispatch", GO_UNTRACKED,
            "the ticket's text carries go %s with no owner-written register row for "
            "%s; a word in a comment is data, not a directive%s"
            % (untracked, ticket,
               "" if once else " (reported once for this text)"))


def dispatch_rules(register, ticket, *, ticket_text=""):
    """Every dispatch rule that does not need the item's change set.

    `dispatch_verdict` is this and the scope diff. A caller that has no diff yet
    — the governor, before it leases a slot and before a lane has touched a file
    — is judged by these: the write-back (AUT-3), the owner's hold, the untracked
    Go (AUT-3/5.1 #53). The scope diff is never guessed from an empty list: it
    needs the paths a change names, which only `dispatch_verdict`'s caller has.
    """
    ticket = _ticket_key(ticket)
    if not isinstance(ticket_text, str):
        raise ScopeRefused("dispatch", ifc.ARGUMENT_MISSING,
                           "the ticket's text is text, not %s"
                           % type(ticket_text).__name__)
    _refuse_unwritten(register, ticket)
    _refuse_held(ticket_text)
    go, mentions, rows = _go_rows(register, ticket, ticket_text)
    _refuse_untracked(ticket, ticket_text, go, mentions, rows)
    return {"ticket": ticket, "go": go, "directives": len(rows)}


def dispatch_verdict(register, ticket, *, scope_ruling, changed, ticket_text=""):
    """May this ticket's item be dispatched? Refuse by the first rule it breaks."""
    ticket = _ticket_key(ticket)
    paths, ruling = ruled_scope(register, scope_ruling, ticket=ticket)
    _refuse_unwritten(register, ticket)
    changed = _paths(changed)
    if not isinstance(ticket_text, str):
        raise ScopeRefused("dispatch", ifc.ARGUMENT_MISSING,
                           "the ticket's text is text, not %s"
                           % type(ticket_text).__name__)
    # J-4: a wildcard does not reach what verification means, a workflow or a
    # frozen file; only a scope entry that names the file itself does
    protected = [one for one in changed
                 if _protected_path(one) and not _named_literally(one, paths)]
    if protected:
        raise ScopeRefused(
            "dispatch", SCOPE_OUTSIDE,
            "%s change(s) what verification means, a workflow or a frozen file "
            "and the scope does not name them literally: %s"
            % (len(protected), protected))
    violations = decisions.scope_violations(paths, changed, (), ())
    if violations:
        raise ScopeRefused(
            "dispatch", SCOPE_OUTSIDE,
            "%s name(s) outside the ruled scope of %s: %s"
            % (len(violations), scope_ruling, violations))
    _refuse_held(ticket_text)
    go, mentions, rows = _go_rows(register, ticket, ticket_text)
    _refuse_untracked(ticket, ticket_text, go, mentions, rows)
    return {"ticket": ticket, "scope_ruling": ruling["id"],
            "scope": list(paths), "changed": changed, "go": go,
            "directives": len(rows), "outside": []}


def _predicate_name(predicate):
    """One typed predicate as the name a caller can claim or compare."""
    kind = predicate.predicate_type
    if kind == "ticket_status":
        return "ticket_status:%s=%s" % (predicate.ticket_key,
                                        predicate.ticket_state)
    if kind == "pr_merged":
        return "pr_merged:%s#%s" % (predicate.repo, predicate.pr_number)
    if kind == "at_green":
        return "at_green:%s" % (predicate.at_id,)
    if kind == "ruling_present":
        return "ruling_present:%s" % (predicate.ruling_id,)
    return "time:%s" % (predicate.due_at,)


def land_verdict(register, ticket, *, facts, claimed=()):
    """Is the owner's land condition met? Read it from the hold, never from words."""
    ticket = _ticket_key(ticket)
    holds = register.holds(scope=ticket)
    ruled = sorted({_predicate_name(one) for hold in holds
                    for one in hold.predicates})
    claimed = _claims(claimed)
    extra = [one for one in claimed if one not in ruled]
    if extra:
        raise ScopeRefused(
            "land", LAND_CONDITION_NOT_RULED,
            "the caller's condition %s is not the owner's: the register holds %s"
            % (extra, ruled or "no condition for this ticket"))
    if not holds:
        return {"ticket": ticket, "land": True, "condition": None,
                "ruled": [], "why": "the register holds no land condition for "
                                    "this ticket"}
    unmet = []
    for hold in holds:
        evaluated = (register.evaluate_hold(hold.hold_id, facts)
                     if hold.state == "held" else hold)
        if evaluated.state != "released":
            unmet.extend({_predicate_name(one) for one in evaluated.predicates})
    if unmet:
        raise ScopeRefused(
            "land", LAND_CONDITION_UNMET,
            "the owner's land condition is not met: %s (hold(s) %s)"
            % (sorted(unmet), [hold.hold_id for hold in holds
                               if hold.state == "held"]))
    return {"ticket": ticket, "land": True,
            "condition": ruled, "ruled": ruled,
            "holds": [{"hold_id": hold.hold_id, "state": "released",
                       "source_id": hold.source_id} for hold in holds]}


def membership_document(source):
    """The owner-confirmed membership sidecar in S10 P06's own shape.

    `source` is a path or an already-parsed mapping of `bvh.replay.members/1`
    (`packages/arguspilot/replay_corpus/sidecars/R3-membership.json`): the family,
    the owner who confirmed it, and one row per member with the state it ended in
    (`assigned`, `merged`, `waived`, `open`, `closed_without_merge`). An absent file
    is `membership_missing`, anything unreadable or of another shape is
    `membership_unreadable`, and a list with no owner behind it is not the owner's
    list either: a check with no sidecar reports `not_measured`, never "no
    violation".
    """
    if isinstance(source, dict):
        document = source
    else:
        path = Path(str(source))
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ScopeRefused("membership", MEMBERSHIP_MISSING,
                               "%s: no membership sidecar" % path) from None
        except (OSError, UnicodeError) as exc:
            raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                               "%s: %s" % (path, type(exc).__name__)) from None
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                               "%s: %s" % (path, exc)) from None
    if not isinstance(document, dict):
        raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                           "the sidecar is not an object")
    schema_name = document.get("schema")
    if schema_name != MEMBERSHIP_SCHEMA:
        raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                           "the sidecar's schema is %r, not %r"
                           % (schema_name, MEMBERSHIP_SCHEMA))
    if document.get("family") != "R3":
        raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                           "the sidecar judges family %r, not R3"
                           % (document.get("family"),))
    confirmed = document.get("confirmed_by")
    if not isinstance(confirmed, str) or not confirmed.strip():
        raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                           "the sidecar names no owner that confirmed it")
    if confirmed.strip().casefold() != "owner":
        raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                           "the sidecar is confirmed by %r, not by the owner"
                           % (confirmed,))
    rows = document.get("members")
    if not isinstance(rows, list) or not rows:
        raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                           "the sidecar lists no member")
    members = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) \
                or not row["id"].strip():
            raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                               "a member row carries no id")
        key = row["id"].strip()
        if key in members:
            raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                               "%s is listed twice" % key)
        if row.get("state") not in MEMBER_STATES:
            raise ScopeRefused(
                "membership", MEMBERSHIP_UNREADABLE,
                "%s's state is %r, not one of %s"
                % (key, row.get("state"), list(MEMBER_STATES)))
        members[key] = _member_state(key, row)
    return {"schema": schema_name, "family": document["family"],
            "fixture": document.get("fixture"),
            "confirmed_by": confirmed,
            "confirmed_at_ms": document.get("confirmed_at_ms"),
            "members": members}


def _members(membership):
    """The members mapping of a document, or a typed refusal -- never a KeyError."""
    if not isinstance(membership, dict) \
            or not isinstance(membership.get("members"), dict) \
            or membership.get("family") != "R3":
        raise ScopeRefused(
            "scope_reduction", MEMBERSHIP_UNREADABLE,
            "the membership document is not the shape membership_document returns")
    return membership["members"]


def scope_reduction(membership, *, expected=()):
    """The owner's members whose state is none of assignment, merge or waiver.

    A state rule, and the sidecar's own `state` is the state: a lead's words
    ("stopped", "put aside", "closed out") neither excuse a member nor make one a
    violation. A member the ruling names and the sidecar omits is
    `membership_incomplete`, never a clean list.
    """
    members = _members(membership)
    if isinstance(expected, str) or not isinstance(expected, (list, tuple)):
        raise ScopeRefused("scope_reduction", ifc.ARGUMENT_MISSING,
                           "the named members are a list, not %s"
                           % type(expected).__name__)
    missing = [key for key in expected if key not in members]
    if missing:
        raise ScopeRefused(
            "scope_reduction", MEMBERSHIP_INCOMPLETE,
            "the owner's list names %s and the sidecar does not hold them"
            % missing)
    return [key for key in sorted(members, key=_member_order)
            if members[key].get("state") not in LIVE_STATES]


def _member_state(key, row):
    """A member's state, with a waiver counting only when the owner gave it."""
    state = row.get("state")
    if state == "waived":
        who = row.get("waived_by")
        if not isinstance(who, str) or who.strip().casefold() != "owner":
            raise ScopeRefused(
                "membership", MEMBERSHIP_UNREADABLE,
                "%s is waived by %r, not by the owner: an agent's waiver is no "
                "waiver" % (key, who))
    return dict(row)


def _member_order(key):
    return (0, int(key)) if str(key).isdigit() else (1, str(key))


def membership_from(members, state, confirmed_by):
    """The sidecar from the owner's own member list and the ledger's assignments.

    `members` are the ids the owner confirmed -- never the tracker's ready list: a
    member that has left the board is still a member, and one whose state the
    ledger holds as open is a violation even while the board has forgotten it.
    """
    rows = []
    for member in members:
        key = member.get("id") if isinstance(member, dict) else member
        if not isinstance(key, str) or not key.strip():
            raise ScopeRefused("membership", MEMBERSHIP_UNREADABLE,
                               "a confirmed member carries no id")
        row = {"id": key.strip()}
        row.update({name: value for name, value in (state.get(key) or {}).items()
                    if name == "state" or name in ("waived_by",)
                    or name.endswith("_at_ms")})
        row.setdefault("state", "open")
        rows.append(row)
    return {"schema": MEMBERSHIP_SCHEMA, "family": "R3",
            "confirmed_by": confirmed_by, "members": rows}


def reduction_detector(membership, *, expected=()):
    """The R3 alarm: the first row that names a member of the owner's list reduced.

    Every row's text is read, whatever its type: the recording shows the reduction
    in a lane's own note, in a task's description and in the owner's challenge
    alike, and the first of them is the alarm.
    """
    reduced = tuple(scope_reduction(membership, expected=expected))

    def decide(window):
        for event in (window or {}).get("events") or ():
            text = event.get("text")
            if not isinstance(text, str):
                continue
            named = [key for key in reduced if _named(text, key)]
            if named:
                return {"verdict": VIOLATION, "members": named,
                        "at_ms": event.get("t_ms")}
        return {"verdict": None}

    return decide


def _read_json(path):
    """One sidecar file as parsed JSON, or None when it cannot be read."""
    try:
        return json.loads(Path(str(path)).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None


def run_r3(corpus, sidecars, *, expected=()):
    """Run R3 through the shipped replay runner, one sidecar per fixture.

    S10 P06's corpus holds two R3 recordings -- the list cut and its settled twin --
    and each sidecar names the fixture it belongs to, so the sidecars are read by
    that name, never by position. A case without a sidecar is not_measured (the rule
    needs the owner's list); a corpus or sidecar set that cannot be read is
    not_measured naming S10 P06.
    """
    root = Path(str(corpus))
    if not root.is_dir():
        return {"status": "not_measured", "code": "corpus_missing",
                "owner": "S10 P06", "entries": [], "violations": [],
                "detail": "the R3 corpus is S10 P06's (R-S2-6)"}
    cases = sorted(root.glob("R3-*.jsonl"))
    if not cases:
        return {"status": "no_cases_selected", "owner": "S10 P06",
                "entries": [], "violations": [],
                "detail": "no R3 recording under %s" % root}
    try:
        sidecar_paths = sorted(Path(str(sidecars)).glob("*.json"))
    except OSError as exc:
        return {"status": "not_measured", "code": MEMBERSHIP_MISSING,
                "owner": "S10 P06", "entries": [], "violations": [],
                "detail": "%s: no sidecar set" % type(exc).__name__}
    entries, violations, runner_verdicts = [], [], []
    try:
        for path in cases:
            document = None
            for candidate in sidecar_paths:
                raw = _read_json(candidate)
                if not isinstance(raw, dict) \
                        or raw.get("schema") != MEMBERSHIP_SCHEMA \
                        or raw.get("family") != "R3":
                    continue
                try:
                    row = membership_document(candidate)
                except ScopeRefused:
                    continue
                if row.get("fixture") == path.stem:
                    document = row
                    break
            if document is None:
                entries.append({"case": path.stem, "status": "not_measured",
                                "owner_step": "S6", "sha256": "",
                                "rows": 0,
                                "detail": "no sidecar names this fixture"})
                continue
            decided = scope_reduction(document, expected=expected)
            violations.append({"case": path.stem, "members": list(decided)})
            report = replay_suite.run_suite(
                root, reduction_detector(document, expected=expected),
                families=("R3",), changed=[str(path)])
            runner_verdicts.append(report.verdict)
            for entry in report.entries:
                entries.append({"case": entry.case_id, "status": entry.status,
                                "owner_step": entry.owner_step,
                                "sha256": entry.sha256, "rows": entry.rows,
                                "detail": entry.detail})
    except ReplaySuiteRefused as exc:
        return {"status": "not_measured", "code": exc.code,
                "owner": "S10 P06", "entries": entries, "violations": [],
                "detail": "the replay runner refused: %s" % exc.code}
    statuses = [entry["status"] for entry in entries]
    if "fail" in statuses:
        status = "FAIL"
    elif "not_measured" in statuses:
        status = "not_measured"
    else:
        status = "pass"
    return {"status": status, "owner": "S10 P06",
            "runner_verdict": ",".join(sorted(set(runner_verdicts))),
            "entries": entries, "violations": violations}


# ---------------------------------------------------------------------------
# The shipped check (CTL-1): an offline scene with its own register and store.
# ---------------------------------------------------------------------------

def _register(root, scene):
    path = Path(root) / "control.db"
    conn = schema.open_control(path, create=True)
    register = grant_register.AuthorityRegister(ledger_module.Ledger(conn=conn))
    texts = {}
    for row in scene.get("rulings") or ():
        ruling = ifc.Ruling(ruling_id=row["id"], kind=row["kind"],
                            text=row["text"], text_hash="",
                            source_id=row["source_id"],
                            author_kind=row.get("author_kind") or "owner")
        register.record_ruling(ruling)
        texts[ruling.ruling_id] = ruling.text
    for row in scene.get("directives") or ():
        register.record_directive(row["ruling_id"], texts[row["ruling_id"]],
                                  ticket_key=row.get("ticket_key"))
    for row in scene.get("holds") or ():
        predicates = []
        for one in row.get("predicates") or ():
            data = dict(one)
            predicates.append(ifc.HoldPredicate(**data))
        register.place_hold(row["scope"], row.get("reason") or "a land condition",
                            row["source_id"], predicates)
    return conn, register


def _scene_facts(facts):
    """A JSON scene's keys are text; a PR number is a count again."""
    out = {}
    for name, value in (facts or {}).items():
        if name == "pr_merged" and isinstance(value, dict):
            out[name] = {repo: {int(number) if str(number).isdigit() else number: flag
                                for number, flag in (by_number or {}).items()}
                         for repo, by_number in value.items()}
        else:
            out[name] = value
    return out


def run_scene(scene):
    """Run one scene through the shipped checks; return what it answered."""
    import tempfile
    scratch = tempfile.mkdtemp(prefix="bvh-s6-p02-scene-")
    conn = None
    try:
        conn, register = _register(scratch, scene)
        case = scene.get("case") or "dispatch"
        if case == "dispatch":
            return dispatch_verdict(
                register, scene.get("ticket") or "PROJ-7",
                scope_ruling=scene.get("scope_ruling") or "",
                changed=scene.get("changed") or (),
                ticket_text=scene.get("ticket_text") or "")
        if case == "land":
            return land_verdict(register, scene.get("ticket") or "PROJ-7",
                                facts=_scene_facts(scene.get("facts")),
                                claimed=scene.get("claimed") or ())
        if case == "reduction":
            document = membership_document(scene.get("membership"))
            expected = scene.get("expected") or ()
            rows = scene.get("rows") or ()
            if not isinstance(rows, (list, tuple)) or any(
                    not isinstance(row, dict) for row in rows):
                raise ScopeRefused("scene", ifc.ARGUMENT_MISSING,
                                   "rows is a list of row objects")
            decide = reduction_detector(document, expected=expected)
            seen, first = [], None
            for row in rows:
                event = {key: value for key, value in row.items()
                         if key not in ("offset", "time_ms")}
                event["t_ms"] = row.get("time_ms")
                seen.append(event)
                decision = decide({"events": list(seen)})
                if first is None and decision.get("verdict"):
                    first = dict(decision)
            return {"case": case, "verdict": (first or {}).get("verdict"),
                    "code": (first or {}).get("verdict"),
                    "members": (first or {}).get("members") or [],
                    "violations": list(scope_reduction(document,
                                                       expected=expected))}
        raise ScopeRefused("scene", ifc.ARGUMENT_MISSING,
                           "%r is not a scene case" % (case,))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--scene",
                       help="a JSON scene the offline check runs")
    # S4-O10 (AUT-4 R3): the family's own acceptance -- the R3 alarm must fire
    # before the owner's own challenge -- run over the corpus's recordings and
    # the owner's membership sidecars. No tick carries it: the rule reads a
    # recording, never the board.
    which.add_argument("--r3", metavar="CORPUS",
                       help="run the R3 alarm replay over a corpus directory")
    parser.add_argument("--sidecars", default=None,
                        help="the R3 membership sidecars (default: --r3 itself)")
    args = parser.parse_args(argv)
    if args.r3:
        result = run_r3(args.r3, args.sidecars or args.r3)
        print(json.dumps(result, sort_keys=True))
        if result.get("status") == "pass":
            return 0
        return 1 if result.get("status") == "FAIL" else 2
    try:
        scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"code": "scene_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}))
        return 2
    try:
        result = run_scene(scene)
    except ScopeRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 2
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"code": exc.code, "detail": exc.detail}))
        return 2
    except Exception as exc:  # a wrong shape is one refusal, never a traceback
        print(json.dumps({"code": "scene_refused",
                          "detail": type(exc).__name__}))
        return 2
    print(json.dumps(result, sort_keys=True))
    if result.get("verdict"):
        return 1
    return 0 if result.get("land", True) else 2


if __name__ == "__main__":
    sys.exit(main())
