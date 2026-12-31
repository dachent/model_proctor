#!/usr/bin/env python3
"""owner_channel — the owner's comment is the one act, read by the governor (AUT-2).

AUT-2: *the owner channel is a tracker or PR comment authored by the owner's
account id; transcripts never count.* One tick, one read, one act, and these are
the rules the lead's reading of this file put in writing (OPS-B, 2026-12-26):

  1. **Old words do not count.** An item's answers are read only from comments
     that come **after** the governor's own opening for that item, in the
     platform's own order: the page's comment id for an incident, the placing
     comment's id for a hold, the PR itself for a pull request. An item with no
     page of its own has nothing that can answer it, and the answer says so.
  2. **Whose words, per platform.** A tracker comment's author is the project's
     `tracker.owner`, a code-host comment's the project's `code.owner`: Jira
     spells one an account id and a code host another, and one name for both
     would never match or match the wrong one. A project that names neither is
     `not_configured`, and that is a fact the preflight and the doctor state.
  3. **The PR's comments are the PR's.** They are read from the code host
     (`read_pr_comments`), never from the ticket's thread.
  4. **A word is not lost.** A comment is marked read only when its act was
     taken or refused for good; a store busy, a tracker down or any other
     transient fault leaves it unread, and the next tick applies it — once.
  5. **A grant is typed.** Scope and action come from the ask or the PR the
     governor opened, and the expiry is the plan's default (24 h) or, for the
     owner's `GRANT MERGE` line, the time written (never further away than that
     same 24 h); one use; an act for ticket A never allows more than that item
     named. A WAIVE answers no item this build has, and a Done ask is answered
     by `DONE <KEY> <hash>` with the asked record's own hash alone (AK-6).
  6. **Nothing grows when nothing happens.** An item's cursor event is written
     only when a comment was read or an answer written.
  7. **The owner sees the answer.** One short comment on the item's own thread
     per act taken or not understood — and on an unclear comment, the lines that
     would have worked — written once, by the gate, with its own key.

Under one login the author cannot be proven, only read (3.1); every record says
**stated, not proven**, and the comment id is what an auditor follows.

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(_HERE),
              str(Path(__file__).resolve().parents[1] / "bar")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import grant_register  # noqa: E402
import incidents_store  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import ledger as ledger_module  # noqa: E402
import owner_lines  # noqa: E402
import tracker_text  # noqa: E402

INTERFACE = "OwnerChannel"
EVENT = "owner_channel"
FIGURE = "owner_account"
STATED = "stated, not proven, under one login"
#: What each act answers, by item kind. A kind absent here is not an answer.
ACTS = {
    # W-6: a Done ask is answered by `DONE <KEY> <hash>` only, so GO/LAND
    # answer a hold and never an ask or a pull request: only `GRANT MERGE`
    # makes a merge grant (AK-2).
    "GO": ("hold",),
    "LAND": ("hold",),
    # AUT-4/AUT-2: the owner's scope word (and its withdrawal) is about the
    # TICKET, so it can answer any item that stands on it -- a hold included,
    # and a ticket the governor watches with no item at all (`scope`)
    "SCOPE": ("hold", "ask", "pr", "scope"),
    "WITHDRAW": ("hold", "ask", "pr", "scope"),
    # AK-6: WAIVE answers no item this build has: a Done ask is answered by
    # DONE with the asked record's hash alone, and its member waiver waits for
    # the reader that spends it.
    "WAIVE": (),
    # AK-6: DONE answers the Done ask -- with the asked record's hash.
    "DONE": ("ask",),
    "CLOSE": ("incident",),
    # AUT-1#2: the merge exception is issued on the pull request's own item
    "GRANT": ("pr",),
    "WITHDRAW_GRANT": ("pr",),
}
#: The acts the operator's spool verbs read from the owner's own comment
#: (`relay_verb.resolve`, `operator_verbs.decide_grant`/`condition_met`): the
#: stage leaves their lines alone -- they answer no item, and refusing them as
#: another item's act is no error (W-5).
OPERATOR_KINDS = ("RESOLVE", "DECIDE", "MET")
#: The plan's default for a grant (AUT-1's 24 h grant); the owner's line names
#: no expiry, so this is the one number a grant gets.
GRANT_TTL_SECONDS = 24 * 60 * 60
#: The tracker kinds whose comments have a platform source form (AUT-2).
HOSTS = {"jira": "jira", "bitbucket": "bitbucket", "github": "github"}
COMMENT_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)
#: `<host>:comment:<id>`, the whole source id: the host is checked, not skipped.
PLATFORM = re.compile(r"([a-z]+):comment:([1-9][0-9]{0,19})", re.ASCII)
#: A refusal the act earns by its **content** or by the register's own rules: the
#: same comment would earn it again, so the word is spent. Everything else —
#: `lock_held`, `adapter_unknown`, `version_conflict`, `stale_revision`,
#: `lease_held`, `spool_unreadable`, and any code this file does not know — is
#: transient, and the comment stays unread for the next tick (the lead's OPS-B 5).
FINAL = (
    "argument_missing",              # the act does not say what it needs
    "request_invalid",               # a value the act carries is impossible
    "schema_refused",                # the item or the store's rule is not this
    "case_collision",                # the same id in another case exists
    "illegal_transition",            # the register will not move there
    "transcript_not_approval",       # a transcript is never an approval
    "kind_refused",                  # not this item's kind of act
    "grant_consumed",                # this approval is spent
    "grant_expired",                 # the register says it is past
    "grant_missing",                 # no such grant to activate
    "grant_relay_active",            # a relay approves nothing
    "hold_predicate_required",       # a hold needs typed predicates
    "policy_refused",                # the gate refuses the record
    "not_implemented",               # this host cannot take the answer
)


# -- who ---------------------------------------------------------------
def _project(governor):
    try:
        import wiring
        return getattr(wiring.project_of(governor), "config", None) or {}
    except Exception:                          # noqa: BLE001 - no project, no names
        return {}


def accounts(governor):
    """(tracker owner, code-host owner, tracker kind, code-host kind)."""
    config = _project(governor)
    code = config.get("code") if isinstance(config, Mapping) else None
    tracker = config.get("tracker") if isinstance(config, Mapping) else None
    def _own(block):
        value = block.get("owner") if isinstance(block, Mapping) else None
        return value.strip() if isinstance(value, str) else ""
    return (_own(tracker), _own(code),
            str(tracker.get("kind") or "") if isinstance(tracker, Mapping) else "",
            str(code.get("host") or "") if isinstance(code, Mapping) else "")


def _principal(governor, channel):
    """The platform's own "who am I": the credential's account, or "".

    The tracker answers it with its "myself" call (AUT-2: the platform's word,
    never a declared name). A code host has no such call in this port, and a
    refused or empty answer is `unknown`, never a guess.
    """
    if channel != "tracker":
        return ""
    ask = getattr(getattr(governor, "tracker", None), "principal_account", None)
    if not callable(ask):
        return ""
    try:
        return str(ask() or "").strip()
    except Exception:                          # noqa: BLE001 - unknown, not a guess
        return ""


def own_account(governor, channel="tracker", ticket=None, thread=None):
    """The account the governor itself writes as, on this channel, or "".

    Stated by the platform, not by us. The platform's "myself" answer is the
    credential's own account and is asked first — that is the honest source on a
    fresh ticket, where the governor has written no page to state it. A page of
    ours on an item (or on the ticket, when `ticket` is given) states the same
    fact and is the fallback for an adapter that cannot answer "myself": the
    store holds our comment's remote id and the thread states that comment's
    `author_id`. `thread` is a caller's already-read copy of the ticket's
    comments (one read per tick, not two). A code host has no "myself" call in
    this port and states its own account of the credential it writes with
    (`BitbucketHost.identity`); that answer is the one read there. Nothing
    readable yet is `unknown`, and an unknown account takes no owner act (under
    one login the governor and a lane cannot be told apart). A declared name
    never stands alone: it may only confirm what the platform answers.
    """
    if channel != "tracker":
        ask = getattr(getattr(governor, "code_host", None), "identity", None)
        if callable(ask):
            try:
                ours = str(ask("owner_channel") or "").strip()
            except Exception:                  # noqa: BLE001 - unknown, no guess
                ours = ""
            if ours:
                return ours
    answered = _principal(governor, channel)
    if answered:
        return answered
    ids = _own_comments(governor)
    if not ids:
        return ""
    for item in items_of(governor):
        if (item.get("channel") or "tracker") != channel:
            continue
        if item.get("floor") not in ids:
            continue
        try:
            thread = _thread(governor, item)
        except Exception:                      # noqa: BLE001 - unknown, not a guess
            continue
        for comment in thread or ():
            if str(getattr(comment, "comment_id", "")) in ids:
                author = str(getattr(comment, "author_id", "") or "")
                if author:
                    return author
    if ticket:
        # AUT-3#1: the ticket's own thread states the same author a page on an
        # item does; a ticket with no item waiting still lets the platform say
        # whose words are ours
        if thread is None:
            try:
                thread = list(governor.tracker.read_comments(ticket) or ())
            except Exception:                  # noqa: BLE001 - unknown, not a guess
                return ""
        for comment in thread or ():
            if str(getattr(comment, "comment_id", "")) in ids:
                author = str(getattr(comment, "author_id", "") or "")
                if author:
                    return author
    return ""


def _own_comments(governor):
    """The remote ids of the comments the governor itself wrote."""
    conn = governor.store().connection()
    out = set()
    try:
        for row in conn.execute("SELECT remote_id FROM remote_write_results "
                                "WHERE remote_id IS NOT NULL"):
            if row[0] is not None and str(row[0]).strip():
                out.add(str(row[0]))
    except Exception:                          # noqa: BLE001 - no table, no ids
        pass
    try:
        # a page the governor wrote is its own comment, whatever the intent
        # table holds: the page event carries the comment id the platform gave it
        for row in conn.execute("SELECT payload FROM events WHERE "
                                "entity_type='page'"):
            try:
                body = json.loads(row[0] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict) and body.get("comment_id"):
                out.add(str(body["comment_id"]))
    except Exception:                          # noqa: BLE001 - no pages, no ids
        pass
    return out


NL = chr(10)
#: What a page shows of a **foreign side** text (a council's row, a lane name, a
#: reason): bounded, and the cut is stated (r37). Owner-approved text is never
#: bounded: an owner must not answer a question whose words were cut.
TEXT_LIMIT = 200
#: What the tracker takes in one comment: Jira's documented maximum, 32,767
#: characters (support.atlassian.com, the `comment` field). A page over it is no
#: page: the Done ask is refused by name and an incident is recorded instead.
PAGE_LIMIT = 32767
#: The line breaks and control characters a one-line page never carries, beside
#: the Cc class: U+2028/U+2029 are line/paragraph separators and U+0085 a next
#: line, each of which a terminal and a tracker render as a new line.
BREAKS = ("\n", "\r", "\t", chr(0x2028), chr(0x2029), chr(0x85))
#: What a masked span reads as; the page says so once when it stands in the text.
MASK = "[masked]"


def safe_text(value, limit=None):
    """One line of a text: control characters become spaces, secrets are masked,
    and **only when a limit is given** the text is cut, with the cut stated.

    The one function every page uses for text someone else wrote (r35), and the
    one that carries r37's rule: the text the **owner approves** -- an item's
    words, a proof, a receipt, the acceptance text, the commit -- is passed with
    no limit and goes out whole; only a **foreign side** text (a council's
    summary, its reason, an actor, a lane name) is bounded, and then the page
    says `(cut, N characters)` instead of silently shortening it. A secret is
    replaced with `[masked]`, never left to refuse the page, and the page states
    that the mask stands in for the text (the hash the owner answers with is the
    record's own, over the unmasked text: `done_page`).
    """
    text = "" if value is None else str(value)
    kept = []
    for char in text:
        if char in BREAKS or unicodedata.category(char) in ("Cc", "Cf", "Zl",
                                                            "Zp"):
            kept.append(" ")
        else:
            kept.append(char)
    text = " ".join("".join(kept).split())
    text = _masked(text)
    return _bounded(text, limit)


def safe_block(value, limit=None):
    """A quoted block (the acceptance text): its own lines stay, every other
    control character becomes a space, secrets are masked, and only a given
    `limit` cuts it (with the cut stated). With no limit it goes out whole."""
    text = "" if value is None else str(value)
    kept = []
    for char in text:
        if char in ("\n",):
            kept.append(char)
        elif char in ("\r", "\t") or unicodedata.category(char) in (
                "Cc", "Cf", "Zl", "Zp"):
            kept.append(" ")
        else:
            kept.append(char)
    text = "\n".join(" ".join(line.split()) for line in "".join(kept).split("\n"))
    text = _masked(text)
    return _bounded(text, limit)


def _bounded(text, limit):
    """`text` whole, or cut to `limit` with "(cut, N characters)" (r37)."""
    if limit is None or len(text) <= limit:
        return text
    dropped = len(text) - limit
    return (text[:limit].rstrip()
            + " (cut, %d characters)" % dropped)


def _masked(text):
    """The text with every span the outbound scanner finds replaced (r35)."""
    if not text:
        return text
    try:
        import scan_engine
        answer = scan_engine.scan_text(text)
    except Exception:                          # noqa: BLE001 - the gate scans it
        return text
    findings = list(getattr(answer, "findings", ()) or ())
    if not findings:
        return text
    starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
    spans = []
    for one in findings:
        line = int(getattr(one, "line", 0) or 1)
        line = min(max(1, line), len(starts))
        start = starts[line - 1] + max(0, int(getattr(one, "column", 0) or 1) - 1)
        length = max(1, int(getattr(one, "length", 0) or 1))
        spans.append((start, min(len(text), start + length)))
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + MASK + text[end:]
    return text


MARKER = "bvh:"


def _is_ours(comment, own_ids, owner=""):
    """A comment the governor wrote: by its id, or by the gate's own marker.

    Ours is what our own account wrote (AUT-2). The marker is the key line the
    governor's own posts carry, so it decides only for a comment that is not the
    owner's; a marker in an owner's text says nothing.
    """
    if str(getattr(comment, "comment_id", "")) in own_ids:
        return True
    if owner and str(getattr(comment, "author_id", "") or "") == str(owner):
        return False
    return MARKER in (getattr(comment, "body", "") or "")


def channel_state(governor, channel="tracker"):
    """`ok`, `owner_account_shared` or `owner_account_unknown` for one channel."""
    tracker_owner, code_owner, _tk, _ch = accounts(governor)
    owner = tracker_owner if channel == "tracker" else code_owner
    if not owner:
        return "not_configured"
    mine = own_account(governor, channel)
    if not mine:
        return "owner_account_unknown"
    if mine.lower() == owner.lower():
        return "owner_account_shared"
    return "ok"


def owner_comments(governor, ticket, *, strict=False):
    """The comments on a ticket the owner wrote, oldest first; [] is not read.

    One guard for every reader of the owner's own words, in one place: the
    account the project config names as the tracker's owner (the platform's
    `author_id`, never a display name), a channel the platform says is not
    shared with the governor (`channel_state` is `ok`; under one login an unknown
    or shared account takes nothing), and never a comment the governor wrote
    itself (its own remote ids and its own marker). An unreadable thread is `[]`:
    no words, and the caller names nothing it did not read.

    `strict` is the dispatch rule's reading (AUT-3#1): an account that cannot be
    known, a shared login, or a thread that cannot be read is **raised** with its
    own code instead of `[]`, so the caller holds that ticket by name and never
    mistakes "not read" for "no directives". A project that names no owner is no
    channel at all and answers `[]` in both readings.
    """
    tracker_owner = accounts(governor)[0]
    if not tracker_owner:
        return []
    try:
        comments = list(governor.tracker.read_comments(ticket) or ())
    except Exception:                          # noqa: BLE001 - unreadable, no words
        if strict:
            raise
        return []
    # the thread is read once this tick and handed to the account read too: the
    # page fallback must not read the same ticket a second time
    mine = own_account(governor, "tracker", ticket=ticket, thread=comments)
    if not mine:
        if strict:
            raise ifc.InterfaceRefused(
                INTERFACE, "owner_comments", ifc.ADAPTER_UNKNOWN,
                "owner_account_unknown: the platform states no account for the "
                "governor on the tracker, so whose words are whose cannot be "
                "read")
        return []
    if mine.lower() == tracker_owner.lower():
        if strict:
            raise ifc.InterfaceRefused(
                INTERFACE, "owner_comments", ifc.ADAPTER_REFUSED,
                "owner_account_shared: the owner's account %r is this "
                "governor's own, so an owner act cannot be told from ours "
                "(LED-4#0)" % (tracker_owner,))
        return []
    own = _own_comments(governor)
    out = []
    for comment in comments:
        if not getattr(comment, "comment_id", None):
            continue
        if _is_ours(comment, own, tracker_owner):
            continue
        if str(getattr(comment, "author_id", "") or "") != tracker_owner:
            continue
        out.append(comment)
    return out


def _moment(text):
    """A comment's (or a row's) time as one aware UTC datetime, or None (W-1).

    The adapters' one parser reads the forms the hosts write -- Jira Cloud's
    `.000+0000`, GitHub's `Z`, Bitbucket's `+00:00`, with or without fractions --
    and the store's own `YYYY-MM-DDTHH:MM:SS`; a time it cannot read is None and
    the caller holds (never a string compare, never a naive/aware mix).
    """
    seconds = jira_adapter._moment(text)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def after_restore(conn, comment):
    """R-1: the owner's line that decides must be written **after the restore**.

    The restore that held a grant makes every word written before it unknowable
    ("the store cannot tell which of them a lost write spent"), so only a line
    written later can settle the grant. The latest restore's own time is the
    order; a marker that cannot be read, or a time that cannot be compared, is
    held (`adapter_unknown`), never guessed. A store never restored has no such
    order, and nothing is refused here.
    """
    import resume
    try:
        marker = resume.restore_state(conn)
    except Exception as exc:                   # noqa: BLE001 - unreadable: held
        raise ifc.InterfaceRefused(
            INTERFACE, "after_restore", ifc.ADAPTER_UNKNOWN,
            "the restore marker cannot be read, so no line can be shown to "
            "follow it (%s)" % (type(exc).__name__,)) from None
    if marker.get("state") not in ("unaccepted", "accepted"):
        return
    restored_at = str(marker.get("restored_at") or "")
    written = _moment(getattr(comment, "at", ""))
    began = _moment(restored_at)
    if written is None or began is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "after_restore", ifc.ADAPTER_UNKNOWN,
            "the comment's time (%r) and the restore's (%r) cannot be compared,"
            " so nothing is read as written after it"
            % (getattr(comment, "at", ""), restored_at))
    if written.tzinfo is None:
        written = written.replace(tzinfo=timezone.utc)
    if began.tzinfo is None:
        began = began.replace(tzinfo=timezone.utc)
    if written <= began:
        raise ifc.InterfaceRefused(
            INTERFACE, "after_restore", ifc.REQUEST_INVALID,
            "comment %s was written at %s, before the restore it decides (%s)"
            % (getattr(comment, "comment_id", ""), written, began))


def _after_comment(comment, host, after):
    """The owner's comment must be written after the thing it decides (J-1).

    `after` is `(created_at, source_id)` of that thing. When the thing's own
    source is a comment on this host, the platform's comment order decides;
    otherwise the stored time does. An order this reader cannot establish is
    held (`adapter_unknown`), never guessed.
    """
    created_at, source = after
    match = PLATFORM.fullmatch(str(source or ""))
    if match is not None and match.group(1) == host:
        try:
            written = int(str(comment.comment_id))
            thing = int(match.group(2))
        except (TypeError, ValueError):
            raise ifc.InterfaceRefused(
                INTERFACE, "owner_source", ifc.ADAPTER_UNKNOWN,
                "comment %r and its source %r cannot be ordered"
                % (getattr(comment, "comment_id", ""), source)) from None
        if written <= thing:
            raise ifc.InterfaceRefused(
                INTERFACE, "owner_source", ifc.REQUEST_INVALID,
                "comment %s is not written after the thing it decides "
                "(its source is comment %s)" % (written, thing))
        return
    written = _moment(getattr(comment, "at", ""))
    began = _moment(created_at)
    if written is None or began is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.ADAPTER_UNKNOWN,
            "the comment's time (%r) and the thing's (%r) cannot be compared, "
            "so nothing is read as written after it"
            % (getattr(comment, "at", ""), created_at))
    if written <= began:
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.REQUEST_INVALID,
            "comment %s was written at %s, before the thing it decides (%s)"
            % (getattr(comment, "comment_id", ""), written, began))


def owner_source(governor, source_id, *, ticket, names=(), kind=None, after=None):
    """The owner's own comment `source_id` names, read from the tracker **now**.

    ONE guard for every act that rests on an owner source (AUT-2, J-b's operator
    acts call it next): the id is `<host>:comment:<id>` for **this** tracker (a
    prefix from another platform is not this comment), the comment exists on
    `ticket`, its author is the account the project config names as the
    tracker's owner (and the channel is not shared with the governor), it is
    never the governor's own words, and -- J-1 -- when `kind` is given it is one
    act line of that kind, whose own tokens name every one of `names` whole (a
    substring of a sentence is not a name). `after` is the thing the act
    decides, `(created_at, source_id)`: a comment written before it decides
    nothing. A deterministic fault is refused by name; a thread or a comment
    that cannot be read returns `None` and the act is held (unreadable is never
    "not there", and never a pass).

    Signature: `owner_source(governor, source_id, *, ticket, names=(), kind=None,
    after=None)`.
    """
    _text = str(source_id or "")
    tracker_owner, _code_owner, tracker_kind, _host = accounts(governor)
    host = HOSTS.get(tracker_kind)
    match = PLATFORM.fullmatch(_text)
    if host is None or match is None or match.group(1) != host:
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.ARGUMENT_MISSING,
            "%r is not a %s comment id (`<host>:comment:<positive id>`)"
            % (source_id, host or "tracker"))
    wanted = match.group(2)
    ticket = str(ticket or "").strip()
    if not ticket:
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.ARGUMENT_MISSING,
            "an owner source is read on the ticket the act names")
    if not tracker_owner:
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.ADAPTER_REFUSED,
            "the project names no tracker owner account, so no comment can be "
            "the owner's")
    if channel_state(governor, "tracker") != "ok":
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.ADAPTER_REFUSED,
            "the tracker channel is not a separate owner login, so a comment "
            "cannot be shown to be the owner's")
    own = _own_comments(governor)
    try:
        comments = list(governor.tracker.read_comments(ticket) or ())
    except Exception:                          # noqa: BLE001 - unreadable: held
        return None
    found = [one for one in comments
             if str(getattr(one, "comment_id", "")) == wanted]
    if not found:
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.KEY_LOOKUP_MISSING,
            "there is no comment %s on %s" % (wanted, ticket))
    comment = found[0]
    if _is_ours(comment, own, tracker_owner):
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.TRANSCRIPT_NOT_APPROVAL,
            "comment %s is the governor's own words, not the owner's" % wanted)
    if str(getattr(comment, "author_id", "") or "") != tracker_owner:
        raise ifc.InterfaceRefused(
            INTERFACE, "owner_source", ifc.TRANSCRIPT_NOT_APPROVAL,
            "comment %s was written by %r, not by the project's owner account"
            % (wanted, getattr(comment, "author_id", "")))
    try:
        body = tracker_text.flatten(getattr(comment, "body", "") or "")
    except tracker_text.UnreadableText:
        return None                            # unreadable: held, named
    wanted_names = [str(one) for one in names if one]
    acts = owner_lines.acts_in(comment, author_id=tracker_owner)
    if kind is not None:
        matching = [act for act in acts if act.kind == kind]
        if not matching:
            raise ifc.InterfaceRefused(
                INTERFACE, "owner_source", ifc.REQUEST_INVALID,
                "comment %s is not a whole %s line" % (wanted, kind))
    else:
        matching = acts
    if wanted_names:
        tokens = set()
        for act in matching:
            if act.ticket:
                tokens.add(str(act.ticket))
            if act.value:
                tokens.add(str(act.value))
        if kind is None:
            tokens.update(part for part in body.split() if part)
        missing = [name for name in wanted_names if name not in tokens]
        if missing:
            raise ifc.InterfaceRefused(
                INTERFACE, "owner_source", ifc.REQUEST_INVALID,
                "comment %s names none of %s as its own token"
                % (wanted, ", ".join(sorted(missing))))
    if after is not None:
        _after_comment(comment, host, after)
    return comment


def source_of(governor, comment_id, channel="tracker"):
    """`<host>:comment:<id>`, the register's one form, or a named refusal."""
    tracker_owner, code_owner, tracker_kind, code_host = accounts(governor)
    kind = tracker_kind if channel == "tracker" else code_host
    host = HOSTS.get(kind)
    if host is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "source_of", ifc.ARGUMENT_MISSING,
            "a %r %s has no platform comment id: only jira, bitbucket and "
            "github comments are the owner's channel" % (kind or "no", channel))
    text = str(comment_id)
    if not COMMENT_ID.fullmatch(text):
        raise ifc.InterfaceRefused(
            INTERFACE, "source_of", ifc.ARGUMENT_MISSING,
            "%r is not a platform comment id (a positive whole number)" % (text,))
    return "%s:comment:%s" % (host, text)


# -- the ledger's own reading ------------------------------------------
def _hash(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _events(governor):
    conn = governor.store().connection()
    out = []
    for row in conn.execute("SELECT entity_id, payload, at FROM events WHERE "
                            "entity_type=? ORDER BY seq", (EVENT,)):
        try:
            out.append((row["entity_id"], json.loads(row["payload"] or "{}")))
        except ValueError:
            continue
    return out


def _cursor(governor):
    kept = {}
    for item_id, body in _events(governor):
        if isinstance(body, dict) and isinstance(body.get("seen"), dict):
            kept[item_id] = dict(body["seen"])
    return kept


def _used(governor):
    spent = set()
    for _item, body in _events(governor):
        for one in (body.get("acted") or ()) if isinstance(body, dict) else ():
            spent.add(str(one))
    return spent


def _record(governor, item, at, body):
    payload = dict(body)
    payload.setdefault("item", item["id"])
    payload.setdefault("kind", item["kind"])
    payload.setdefault("proof", STATED)
    store = governor.store()
    conn = store.connection()
    stamp = "%s|%s" % (at, json.dumps(payload, sort_keys=True))
    with store.unit(conn):
        revision = store.current_revision(conn, EVENT, str(item["id"]))
        store.append(conn, ifc.Event(
            event_id="owner_channel:%s:%s" % (item["id"], _hash(stamp)),
            kind="note", entity_type=EVENT, entity_id=str(item["id"]), at=at,
            payload=payload), revision)
    return payload


FRESH = "fresh"


def _figure(governor, at, configured, why, states=None):
    """The accounts, written **when they change** — the doctor reads the newest.

    `configured` is the pair of owners when both are named, else None; `states`
    is each channel's answer (`ok`, `owner_account_shared`,
    `owner_account_unknown`) for the channels **this tick judged**, and the state
    is `configured` only when at least one channel was judged and all of them are
    `ok` (AUT-2 under one login). **No channel judged is `unknown`, never
    `configured`** (READ7-B): the one exception is a store where nothing has ever
    been written, whose own word is `fresh` — it is clean in `doctor` because
    there is nothing yet, not because anything was compared.
    """
    conn = governor.store().connection()
    states = states or {}
    bad = [one for one in states.values() if one != "ok"]
    last = {}
    if row := conn.execute("SELECT payload FROM events WHERE entity_type=? "
                           "ORDER BY seq DESC LIMIT 1",
                           (FIGURE,)).fetchone():
        try:
            last = json.loads(row[0] or "{}")
        except ValueError:
            last = {}
    if configured is None:
        # no owner is named: there is no channel to judge, whatever was judged
        # before (or never). `fresh` is a named owner's word only (J-c).
        state = "not_configured"
        why = why or ("the project names no owner, so no channel can be judged")
    elif states:
        state = "configured" if not bad else bad[0]
        why = why
    elif not last or last.get("state") == FRESH:
        # OPS-B: nothing written yet is no fault, and its own word says so; it
        # stays the word until a channel is first judged (READ7-B, T7-E)
        state = FRESH
        why = why or ("nothing is written yet: no owner item has been paged "
                      "and no channel compared")
    else:
        # a named owner and no judgement this tick: the last judgement stands
        state = last.get("state") or "unknown"
        why = why or "no channel was judged this tick: the last judgement stands"
    body = {"state": state,
            "tracker_owner": configured[0] if configured else "",
            "code_owner": configured[1] if configured else "",
            "channels": dict(states), "why": why}
    if last and all(last.get(k) == body.get(k) for k in
                    ("state", "tracker_owner", "code_owner")):
        return {"state": "unchanged"}
    store = governor.store()
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id="owner_account:%s:%s" % (at, _hash(json.dumps(body,
                                                                   sort_keys=True))),
            kind="note", entity_type=FIGURE, entity_id="accounts", at=at,
            payload=body), store.current_revision(conn, FIGURE, "accounts"))
    return {"state": "written", "figure": body}


def figure(governor):
    """The accounts the governor last stated, for a reader that asks (views)."""
    conn = governor.store().connection()
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? "
                       "ORDER BY seq DESC LIMIT 1", (FIGURE,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0] or "{}")
    except ValueError:
        return None


# -- the items ---------------------------------------------------------
# -- the items ---------------------------------------------------------
def _page_comment(governor, code, parts):
    """The comment id of the page for one condition, or None when unwritten."""
    import pages
    try:
        key = pages.key_for(code, pages.digest_of(list(parts)))
    except Exception:                          # noqa: BLE001 - no key, no floor
        return None
    conn = governor.store().connection()
    row = conn.execute("SELECT payload FROM events WHERE entity_type='page' "
                       "AND entity_id=? ORDER BY seq DESC LIMIT 1",
                       (key,)).fetchone()
    if row is None:
        return None
    try:
        return str((json.loads(row[0] or "{}") or {}).get("comment_id") or "")
    except ValueError:
        return None


def _open_asks(governor):
    """The DoneGate's own asks: its row, its record hash and its comment floor.

    `DoneGate.ask` writes one `done_ask` row per asked record, with the comment
    it posted. That comment is the question, so the answer is read only after
    it; `dispatch.ask_done`'s row is the lane's completion read-back and is no
    question to the owner (the lead's OPS-B 12). An ask is open until the
    owner's answer to **its** question exists (the answer event names the ask's
    key) or the ticket is DONE.
    """
    conn = governor.store().connection()
    asked, answered = {}, set()
    closed = set()
    for row in conn.execute("SELECT entity_id, id, payload, at FROM events "
                            "WHERE entity_type='done_ask_gate' ORDER BY seq"):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        body = body if isinstance(body, dict) else {}
        if not body.get("comment_id"):
            continue                       # the lane's read-back, not a question
        ticket = str(body.get("ticket") or row["entity_id"] or "")
        if not ticket:
            continue
        question = str(body.get("question") or row["id"] or "")
        asked[question] = dict(body, ticket=ticket, question=question,
                              floor=str(body.get("comment_id")), at=row["at"])
    for row in conn.execute("SELECT entity_id FROM events WHERE "
                            "entity_type='answer'"):
        answered.add(str(row["entity_id"]))
    for row in conn.execute("SELECT key, state FROM tickets"):
        if str(row["state"] or "") == "DONE":
            closed.add(str(row["key"]))
    out = []
    for question in sorted(asked):
        body = asked[question]
        ticket = body["ticket"]
        if question in answered or ticket in closed:
            continue
        out.append({"id": "ask:" + question, "kind": "ask", "ticket": ticket,
                    "subject": ticket, "scope": ticket,
                    "occurrence": int(body.get("occurrence") or 1),
                    "floor": body.get("floor"),
                    "page_parts": [("ask", question)],
                    "action": "done", "options": (),
                    "evidence": {one: body.get(one) for one in
                                 ("record_hash", "asked_by")},
                    "question": question, "code": "ask",
                    "record_hash": str(body.get("record_hash") or ""),
                    "channel": "tracker"})
    return out


def _open_completions(governor):
    """`dispatch.ask_done`'s rows: the lane's completion read-back, with its PR."""
    conn = governor.store().connection()
    latest = {}
    for row in conn.execute("SELECT entity_id, payload FROM events WHERE "
                            "entity_type='done_ask' ORDER BY seq"):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or body.get("comment_id"):
            continue
        ticket = str(body.get("ticket") or row["entity_id"] or "")
        if ticket:
            latest[ticket] = body
    return latest


def record_hash_of(governor, ticket):
    """The closure record's own hash for this ticket, or "" when none."""
    try:
        import closure_record
        record = closure_record.ClosureRecord(
            governor.store(), governor.tracker, governor.register()
        ).current(str(ticket))
    except Exception:                      # noqa: BLE001 - no record
        return ""
    return str(getattr(record, "record_hash", "") or "") if record else ""


def done_page(governor, ticket, record):
    """The one question to the owner about `ticket`, or "" when none may be asked."""
    return done_page_or_why(governor, ticket, record)[0]


def done_page_or_why(governor, ticket, record):
    """(text, code): the one question, or ("", why) when no page may be asked.

    r37: the text the **owner approves** goes out whole -- the acceptance text,
    each item's words, its proofs, its receipts and the commit -- with control
    characters replaced and a secret masked (and the page says so). Only a
    foreign side text (a council finding's summary, actor and reason) is bounded,
    and the bound is stated as `(cut, N characters)`. The page is never shortened
    to fit: over `PAGE_LIMIT` there is no page at all and the code is
    `page_too_long`, which the caller records as an incident and pages.

    Pure: it reads and returns text, and writes nothing. The acceptance text is
    `closure_record.acceptance_text` over the ticket's own section, checked with
    `closure_record.is_current` — never a second hash — and every item is
    `item_receipts.items_for`, so a line names the item's words, the test that
    proves it (`proof`) and its receipt id. The ticket's council findings are
    listed too, open or closed with the lead's reason: they never hold, and
    CLO-3 R24 says they are shown in this ask (r33). An item with no proof or no
    receipt means no page at all: a question whose evidence is missing is not
    asked. Silence is stated: the ask stays open and nothing is marked done.
    """
    import closure_record
    import closure_verdict
    import done_ask
    import item_receipts
    import owner_rule
    ticket = str(ticket)
    if record is None:
        return "", None
    try:
        body = governor.tracker.read_ticket(ticket).body or ""
    except Exception:                          # noqa: BLE001 - unreadable
        return "", None
    try:
        parsed = closure_record.parse_acceptance(body)
        answer = owner_rule.for_ticket(governor, ticket,
                                       list(parsed.get("items") or ()))
    except Exception:                          # noqa: BLE001 - unreadable
        return "", None
    if answer.get("state") in ("unreadable", "ambiguous"):
        return "", None
    rule = ""
    if answer.get("state") == "found":
        try:
            rule = closure_record.ClosureRecord(
                governor.store(), governor.tracker, governor.register()
            ).verbatim_rule(answer["ruling_id"])[0]
        except Exception:                      # noqa: BLE001 - no rule
            return "", None
    try:
        verdict = closure_verdict.assess(governor.store().connection(),
                                         record.verdict_id)
        latest = closure_verdict.latest_verdict(governor.store().connection(),
                                                verdict.sprint)
    except Exception:                          # noqa: BLE001 - not read
        return "", None
    if not verdict.usable or latest is None or latest["id"] != record.verdict_id:
        return "", None
    try:
        fresh, _why = closure_record.is_current(record, body, verdict, rule=rule,
                                                conn=governor.store().connection())
    except Exception:                          # noqa: BLE001 - unreadable
        return "", None
    if not fresh:
        return "", None
    items, why = item_receipts.items_for(governor, ticket, rule=rule)
    if why is not None or not items or not items.get("items"):
        return "", None
    for one in items["items"]:
        if not one.get("proof") or not one.get("receipt"):
            return "", None          # an item nobody proved is not asked
    try:
        text = closure_record.acceptance_text(body, rule)
    except Exception:                          # noqa: BLE001 - no text
        return "", None
    # r37: everything the owner approves goes out whole -- no limit is passed
    # for the acceptance text, an item's words, its proofs, its receipts or the
    # commit; only the council's own text (a foreign side text) is bounded.
    rows = ["May %s be marked done?" % safe_text(ticket), ""]
    rows += ["The acceptance this record was issued for, in full:", "",
             safe_block(text), ""]
    rows.append("What proves it:")
    for one in items["items"]:
        rows.append("- %s" % safe_text(one["text"]))
        rows.append("  proven by: %s" % safe_text(", ".join(one["proof"])))
        rows.append("  receipt: %s" % safe_text(one["receipt"]))
    rows.append("")
    council, unread = _council_findings(governor, ticket)
    if unread is not None:
        return "", None            # a findings store that cannot be read is no list
    if council:
        rows.append("Council findings on this ticket (they neither hold nor "
                    "block; CLO-3 R24):")
        for one in council:
            if one.open:
                rows.append("- %s: %s (open)"
                            % (safe_text(one.finding_id),
                               safe_text(one.summary, limit=TEXT_LIMIT)))
            else:
                rows.append("- %s: %s (closed, stated by %s: %s)"
                            % (safe_text(one.finding_id),
                               safe_text(one.summary, limit=TEXT_LIMIT),
                               safe_text(one.closed_by, limit=TEXT_LIMIT),
                               safe_text(one.close_reason, limit=TEXT_LIMIT)))
        rows.append("")
    rows.append("Landed commit: %s" % (safe_text(record.landed_commit)
                                       or "unknown"))
    pr = _ask_pr(governor, ticket)
    if pr:
        rows.append("Pull request: %s" % safe_text(pr))
    rows.append("")
    if MASK in NL.join(rows):
        # the masking is stated, and the hash is the record's own (r37): it was
        # taken at issuance over the unmasked text, and nothing here recomputes it
        rows += ["A secret in the text above was replaced with %s. The line "
                 "below carries the record's own hash, taken over the unmasked "
                 "text: answer with that line exactly." % MASK, ""]
    rows += ["To accept, answer with exactly one line:",
             done_ask.done_line(ticket, record.record_hash), "",
             "That line marks the ticket done. Silence means no: the ask "
             "stays open and nothing is marked done."]
    page = NL.join(rows)
    if len(page) > PAGE_LIMIT:
        # r37: no shorter question -- the owner answers the record's own words
        return "", "page_too_long"
    return page, None


def _council_findings(governor, ticket):
    """(rows, None) or ((), why): the ticket's council findings, both states.

    CLO-3 R24 (r33): a council finding never holds and is **listed in your Done
    ask** -- open, or closed with the lead's reason. Exactly the source
    `council`; a spelling this store did not write is another source.
    """
    import closure_store
    try:
        store = closure_store.ClosureStore(governor.store())
        reading = store.findings(governor.store().connection(), ticket)
    except Exception as exc:                      # noqa: BLE001 - unreadable
        return (), "%s: %s" % (type(exc).__name__, exc)
    if not reading.ok:
        return (), reading.code or "unreadable"
    return tuple(one for one in reading.rows
                 if isinstance(one.source, str) and one.source == "council"), None


def _ask_pr(governor, ticket):
    """The pull request the governor's own Done ask names, or ""."""
    conn = governor.store().connection()
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='done_ask' AND entity_id=? ORDER BY "
                            "seq DESC LIMIT 1", (str(ticket),)):
        try:
            body = json.loads(row[0] or "{}")
        except ValueError:
            return ""
        return str((body or {}).get("pr") or "")
    return ""


def _ask_text(item):
    """What the page tells the owner: the one line, and what saying no is."""
    import done_ask
    ticket = safe_text(item["subject"])
    evidence = ", ".join("%s %s" % (one, safe_text(item["evidence"].get(one)))
                         for one in ("pr", "landed", "branch")
                         if item["evidence"].get(one)) or "none stated"
    record = safe_text(item.get("record_hash") or "")
    if not record:
        return ("May %s be marked done? The evidence: %s.\n\n"
                "No closure record is issued for this ticket yet, so no line "
                "would be accepted; nothing is offered until one is.\n\n"
                "To say no, write nothing: the ask stays open."
                % (ticket, evidence))
    return ("May %s be marked done? The evidence: %s.\n\n"
            "To accept, answer with exactly one line:\n%s\n\n"
            "That line marks the ticket done. To say no, write nothing: the ask "
            "stays open." % (ticket, evidence,
                             done_ask.done_line(ticket, record)))


def ask_items(governor):
    """The Done asks the governor put to the owner, one per question."""
    return _open_asks(governor)


def _lane_tickets(governor):
    """`step/<lane>` -> the lane's ticket, from the governor's own targets (AK-1).

    The branch a lane is placed on is `lane_workspace.branch_of`'s one spelling;
    the ticket is the target's. A branch no lane names has no ticket here.
    """
    try:
        import lane_workspace
    except Exception:                          # noqa: BLE001 - no lane spelling
        lane_workspace = None
    out = {}
    for document in getattr(governor, "targets", ()) or ():
        if not isinstance(document, dict):
            continue
        lane, ticket = document.get("lane"), document.get("tracker_ticket")
        if not isinstance(lane, str) or not lane.strip():
            continue
        if not isinstance(ticket, str) or not ticket.strip():
            continue
        branch = ""
        if lane_workspace is not None:
            try:
                branch = str(lane_workspace.branch_of(lane) or "")
            except Exception:                  # noqa: BLE001 - not a lane
                branch = ""
        out[branch or ("step/%s" % lane)] = ticket.strip()
    return out


def pr_items(governor):
    """The pull requests the lanes' own branches stand on: the host's open list.

    AK-1: the list is the code host's **open** list for the bases the project
    declares -- an open PR is an item before the lane closes and after a fix
    commit moves its head -- and each PR's ticket is the ticket of the lane whose
    branch it is (`step/<lane>`). The lane's completion read-back names a ticket
    for a PR whose branch is no lane yet (the shape older steps knew) and adds a
    PR the host no longer lists; neither is the list itself.
    """
    completions = _open_completions(governor)
    fallback = {}
    for ticket, body in sorted(completions.items()):
        number = str(body.get("pr") or "")
        if number.isdigit():
            fallback.setdefault(number, ticket)
    out, seen = [], set()
    host = getattr(governor, "code_host", None)
    lister = getattr(host, "list_prs", None)
    if callable(lister):
        tickets = _lane_tickets(governor)
        for base in _base_names(governor):
            try:
                listed = list(lister(base) or ())
            except Exception as exc:           # noqa: BLE001 - held, named
                out.append({"id": "prs:" + str(base), "kind": "unreadable",
                            "ticket": None, "why":
                            "the open pull requests of %r were not read (%s)"
                            % (base, getattr(exc, "code", None)
                               or type(exc).__name__)})
                continue
            for view in listed:
                number = str(getattr(view, "number", "") or "")
                if not number.isdigit() or number in seen:
                    continue
                head_ref = str(getattr(view, "head_ref", "") or "")
                ticket = tickets.get(head_ref) or fallback.get(number, "")
                if not ticket:
                    continue                  # no lane, no ticket: no item
                seen.add(number)
                out.append({"id": "pr:" + number, "kind": "pr",
                            "ticket": ticket, "subject": ticket,
                            "scope": ticket, "number": int(number),
                            "action": "merge", "options": (), "floor": "",
                            "page_text": None, "channel": "code_host"})
    for ticket, body in sorted(completions.items()):
        number = str(body.get("pr") or "")
        if not number.isdigit() or number in seen:
            continue
        seen.add(number)
        out.append({"id": "pr:" + number, "kind": "pr",
                    "ticket": ticket, "subject": ticket,
                    "scope": ticket, "number": int(number),
                    "action": "merge", "options": (), "floor": "",
                    "page_text": None, "channel": "code_host"})
    return out


def _lane_ticket(governor, lane):
    """The ticket a lane works on, from the governor's own targets."""
    for document in getattr(governor, "targets", ()) or ():
        if not isinstance(document, dict):
            continue
        if str(document.get("lane")) == str(lane):
            ticket = document.get("tracker_ticket")
            if isinstance(ticket, str) and ticket.strip():
                return ticket.strip()
    return ""


#: The scope forms a grant or a hold can carry a tracker ticket in: the Done
#: grant's own (`done:<ticket>:<record>:<occurrence>`), the ticket-prefixed hold
#: (`ticket:<ticket>`) and a bare ticket key. **One reader**, so a caller cannot
#: split a scope its own way and call another string a ticket.
_DONE_SCOPE = re.compile(r"done:([A-Za-z][A-Za-z0-9_]*-\d+):[0-9a-f]{12}:"
                         r"[1-9][0-9]*")
_TICKET_SCOPE = re.compile(r"ticket:([A-Za-z][A-Za-z0-9_]*-\d+)")
_BARE_TICKET = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")


def scope_ticket(scope):
    """The tracker ticket a grant's (or a hold's) scope names, or None.

    A merge scope (`merge:<repo>#<n>@<head>`) and a lane scope name no tracker
    ticket; nothing here guesses one.
    """
    text = str(scope or "").strip()
    for pattern in (_DONE_SCOPE, _TICKET_SCOPE):
        match = pattern.fullmatch(text)
        if match is not None:
            return match.group(1)
    if _BARE_TICKET.fullmatch(text):
        return text
    return None


def items_of(governor):
    """The items the governor itself opened, each with its page and its floor."""
    out = []
    page = governor.config.get("page_ticket")
    try:
        holds = list(grant_register.AuthorityRegister(governor.store()).holds()
                     or ())
    except Exception as exc:                   # noqa: BLE001 - named, not skipped
        out.append({"id": "register", "kind": "unreadable", "ticket": None,
                    "why": "%s: %s" % (type(exc).__name__, str(exc)[:160])})
        holds = []
    for hold in holds:
        if getattr(hold, "state", "") != "held":
            continue
        ticket = ""
        for predicate in getattr(hold, "predicates", ()) or ():
            if getattr(predicate, "ticket_key", None):
                ticket = str(predicate.ticket_key)
                break
        scope = str(getattr(hold, "scope", "") or "")
        if not ticket and scope.startswith("ticket:"):
            ticket = scope.split(":", 1)[1]
        if not ticket:
            # READ7-B: the line the page offers must be one `owner_lines` reads --
            # every act names a ticket -- so a lane's hold is answered by the
            # lane's own ticket, never by a lane name no act can carry
            ticket = _lane_ticket(governor, scope)
        answer = ticket or page or scope
        out.append({"id": "hold:" + str(hold.hold_id), "kind": "hold",
                    "ticket": ticket or page, "subject": answer,
                    "scope": scope, "hold": hold,
                    "floor": _page_comment(governor, "hold",
                                           [("hold", str(hold.hold_id))]),
                    "page_parts": [("hold", str(hold.hold_id))],
                    "page_text": ("The lane waits on a hold. To let it go, "
                                  "answer with exactly one line: GO %s. "
                                  "To keep waiting, write nothing; the "
                                  "hold stays." % (safe_text(answer),)),
                    "channel": "tracker", "code": "hold"})
    try:
        open_rows = incidents_store.open_incidents(
            governor.store().connection()) or ()
    except Exception as exc:                   # noqa: BLE001
        open_rows = ()
        out.append({"id": "incidents", "kind": "unreadable", "ticket": None,
                    "why": "%s: %s" % (type(exc).__name__, str(exc)[:160])})
    for row in open_rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        lane = row.get("lane")
        out.append({"id": "incident:" + str(row["id"]), "kind": "incident",
                    "ticket": page, "subject": str(row["id"]),
                    "incident": str(row["id"]),
                    "floor": _page_comment(governor, "open_incident",
                                           [("incident", str(row["id"]))]
                                           + ([("lane", lane)] if lane else [])),
                    "channel": "tracker"})
    asks = ask_items(governor)
    for item in asks:
        item["page_text"] = _ask_text(item)
    out.extend(asks)
    out.extend(pr_items(governor))
    # an item that could not be read is kept and named (the stage reports it);
    # every other item must stand on a ticket to be answerable
    return [item for item in out
            if item.get("ticket") or item.get("kind") == "unreadable"]

# -- reading one item --------------------------------------------------
def _thread(governor, item):
    """The item's own comments, in the platform's order, from its own channel."""
    if item.get("channel") == "code_host":
        host = getattr(governor, "code_host", None)
        reader = getattr(host, "read_pr_comments", None)
        if not callable(reader):
            raise ifc.InterfaceRefused(
                INTERFACE, "read", ifc.NOT_IMPLEMENTED,
                "this code host reads no PR comments")
        return list(reader(int(item["number"])) or ())
    return list(governor.tracker.read_comments(str(item["ticket"])) or ())


def _after_floor(comments, floor):
    """Only the comments that come after the item's opening, in the thread."""
    if floor is None:
        return None                        # nothing can answer this item yet
    if floor == "":
        return list(comments)              # the item is its own opening (a PR)
    for index, comment in enumerate(comments):
        if str(getattr(comment, "comment_id", "")) == str(floor):
            return list(comments[index + 1:])
    return None                            # the opening is not in the thread


def _answers(act, item):
    if act.kind not in ACTS or item["kind"] not in ACTS[act.kind]:
        return False
    if act.kind in ("GRANT", "WITHDRAW_GRANT"):
        # the merge act names the pull request's number, not the ticket
        return str(item.get("number") or "") == str(act.ticket or "")
    return str(act.ticket or "") == str(item.get("subject") or "")


def _scope_line(act):
    """The owner's SCOPE/WITHDRAW act as the line `closure_scope` reads."""
    key = str(getattr(act, "ticket", "") or "")
    if str(getattr(act, "kind", "")) == "WITHDRAW":
        return "WITHDRAW SCOPE %s" % key
    return "SCOPE %s: %s" % (key, str(getattr(act, "value", "") or ""))


def _act_id(comment_id, act, revision=""):
    """The act's own id: its comment id, its line, and an edit's revision (J-3)."""
    return "%s-%d%s" % (str(comment_id), int(getattr(act, "line", 0) or 0),
                        revision or "")


def _act_key(comment_id, act, digest):
    """The spent key of one act line: comment id, line and the text it stood in."""
    return "%s:%d:%s" % (str(comment_id), int(getattr(act, "line", 0) or 0),
                         str(digest)[:8])


def act_key(comment, act):
    """The one spent key of an owner comment's act line (J-1)."""
    digest = _hash(tracker_text.flatten(getattr(comment, "body", "") or ""))
    return _act_key(str(getattr(comment, "comment_id", "")), act, digest)


def spent_keys(governor):
    """Every act line already spent, from the owner channel's own events."""
    return _used(governor)


def record_act(governor, conn, verb, comment, act, at=""):
    """Record one operator act's line as spent, in the caller's transaction.

    J-1: one comment line is one act. The key is the comment id, the line and
    the text it stood in; the owner channel's own spent reader (`_used`) sees it,
    so the same line can neither act twice nor act again in the owner stage.
    """
    key = act_key(comment, act)
    store = governor.store()
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id="owner_channel:operator:%s:%s" % (verb, key), kind="note",
            entity_type=EVENT, entity_id="operator:" + str(verb),
            at=at or governor.now(),
            payload={"acted": [key], "verb": str(verb),
                     "comment_id": str(getattr(comment, "comment_id", "")),
                     "line": int(getattr(act, "line", 0) or 0)}),
            store.current_revision(conn, EVENT, "operator:" + str(verb)))
    return key


def _spent_state(comment_id, acts, digest, spent, seen=None):
    """`spent`, `edited` or `new` for one comment, and its act keys.

    J-6/AK-3: a comment this item has already read whose text now stands
    otherwise is an **edited** comment -- whether its earlier text acted (a
    spent act key) or was only read (the item's own seen digest). A comment
    whose own lines are all spent is the same act read again, and is skipped.
    """
    keys = [_act_key(comment_id, act, digest) for act in acts]
    if keys and all(key in spent for key in keys):
        return "spent", keys
    if seen is not None and str(seen) != str(digest):
        return "edited", keys
    for key in spent:
        text = str(key)
        if text == str(comment_id) or text.startswith(str(comment_id) + ":"):
            return "edited", keys
    return "new", keys


def _acts_to_apply(acts, kind=""):
    """Every act of one comment, in its order, with whether it releases a hold.

    J-3: of several scope lines the last rules. AK-5: a comment is read line by
    line, and nothing is dropped silently -- on a hold the last release line
    releases, and a scope line that stands **before** it is applied first, as the
    ruling it is (no release of its own, so the hold releases once). A `GO`
    after the scope line still releases; `GO` before `SCOPE` keeps W-7's one
    record, the scope written inside the release. An earlier release line a
    carrier follows is named in the carrier's answer by the caller.
    """
    kept = [act for act in acts if act.kind not in ("SCOPE", "WITHDRAW")]
    scopes = [act for act in acts if act.kind in ("SCOPE", "WITHDRAW")]
    scope_act = scopes[-1] if scopes else None
    if kind != "hold":
        if scope_act is not None:
            kept.append(scope_act)
        kept.sort(key=lambda act: (getattr(act, "line", 0), act.kind))
        return [(act, False) for act in kept]
    releasing = [act for act in kept if act.kind in ("GO", "LAND")]
    carrier = None
    if releasing:
        carrier = releasing[-1]
    if scope_act is not None and (carrier is None
                                  or int(getattr(scope_act, "line", 0) or 0)
                                  > int(getattr(carrier, "line", 0) or 0)):
        carrier = scope_act            # the scope line is last: it releases too
    out = []
    if scope_act is not None and carrier is not scope_act:
        out.append((scope_act, False))  # the ruling first, then the release
    if carrier is not None:
        out.append((carrier, True))
    out.sort(key=lambda pair: (getattr(pair[0], "line", 0), pair[0].kind))
    return out


def _folded_acts(acts, item, pairs):
    """The comment's other lines the item's one answer covers (AK-5).

    On a hold the applied release line answers the whole comment: a scope line
    before it is its own ruling, and a second release line is that comment's own
    order (one comment releases once, W-7). Those lines are spent with the
    comment, so the ticket's own scope reader does not read them a second time
    and page the owner about a line the hold already answered.
    """
    applied = {id(act) for act, _release in pairs}
    out = []
    for act in acts:
        if id(act) in applied:
            continue
        if act.kind in OPERATOR_KINDS + ("DIRECTIVE",):
            continue
        if _left_to_the_scope_reader(act, item):
            continue
        if act.kind in ("GO", "LAND", "SCOPE", "WITHDRAW") \
                and _answers(act, item):
            out.append(act)
    return out


def _left_to_the_scope_reader(act, item):
    """A SCOPE/WITHDRAW for this item's ticket that this item cannot take (W-3).

    An incident (or any item that takes no SCOPE) reads the ticket's thread for
    its own acts; the ticket's scope is the `scope:<ticket>` item's, so the line
    is left there -- no `act_not_for_this_item`, no page, and not spent.
    """
    if act.kind not in ("SCOPE", "WITHDRAW"):
        return False
    if item["kind"] in ACTS[act.kind]:
        return False
    return str(act.ticket or "") == str(item.get("ticket") or "")


def _scope_reader_covers(item):
    """Is this item the ticket's own SCOPE reader? (W-3, AK-8)

    Only the `scope:<ticket>` item reads a ticket's thread for SCOPE from its
    **own** floor (the ticket's first comment). A pull request reads its own
    comments on the code host, an incident takes only CLOSE, and a hold or an
    ask reads its thread from its own opening: none of them hides a scope line
    written before that opening -- the ticket's reader has it.
    """
    return item["kind"] == "scope"


def _watched_tickets(governor):
    """The tickets the governor watches: its targets' and its page's own."""
    out = []
    for document in getattr(governor, "targets", ()) or ():
        if not isinstance(document, dict):
            continue
        ticket = document.get("tracker_ticket")
        if isinstance(ticket, str) and ticket.strip():
            out.append(ticket.strip())
    page = governor.config.get("page_ticket")
    if isinstance(page, str) and page.strip():
        out.append(page.strip())
    return out


def _scope_items(governor, covered):
    """One SCOPE reader per watched ticket that has no item (J-5).

    The item is the ticket itself: its floor is empty (the ticket's own thread,
    from its first comment), it takes only SCOPE/WITHDRAW, and it writes no
    page. A ticket with an item is already read by that item's thread.
    """
    out, seen = [], set(covered or ())
    for ticket in _watched_tickets(governor):
        if ticket in seen:
            continue
        seen.add(ticket)
        out.append({"id": "scope:" + ticket, "kind": "scope", "ticket": ticket,
                    "subject": ticket, "scope": ticket, "floor": "",
                    "channel": "tracker", "code": "scope"})
    return out


def _expiry(at):
    stamp = at if isinstance(at, datetime) else None
    if stamp is None:
        try:
            stamp = datetime.strptime(str(at)[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            stamp = datetime.now(timezone.utc).replace(tzinfo=None)
    return (stamp + timedelta(seconds=GRANT_TTL_SECONDS)).strftime(
        "%Y-%m-%dT%H:%M:%S")


# -- the merge exception (AUT-1#2) -------------------------------------
def _code_repo(governor):
    """The project's own repository, `owner/name`, or a named refusal."""
    project = _project(governor)
    code = project.get("code") if isinstance(project, Mapping) else None
    repo = code.get("repo") if isinstance(code, Mapping) else None
    if not isinstance(repo, str) or not repo.strip():
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.ADAPTER_REFUSED,
            "the project names no code repository, so no merge grant can be "
            "scoped")
    return repo.strip()


def _merge_moment(text):
    """A time with its zone as one aware UTC moment, or None (MRG-4).

    The zone is required (an expiry without one is a moment nobody named), and
    the time itself is read by the owner channel's one reader (`_moment`), so
    `+0000` and `+00:00` are the same instant here and everywhere else (AK-11).
    """
    value = str(text or "").strip()
    if re.search(r"(?:[zZ]|[+-][0-9]{2}:?[0-9]{2})$", value) is None:
        return None
    return _moment(value)


def _merge_expiry(stamp, at):
    """The written expiry in the store's spelling, or a named refusal (MRG-4)."""
    moment = _merge_moment(stamp)
    if moment is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "a merge grant's UNTIL is a time with its zone "
            "(YYYY-MM-DDTHH:MM:SSZ or a +HH:MM offset); %r is not"
            % (stamp,))
    now = _moment(at)
    if now is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.ADAPTER_UNKNOWN,
            "the tick's own time (%r) cannot be read, so the expiry cannot be "
            "judged" % (at,))
    if moment <= now:
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the grant's expiry (%s) is not in the future" % (moment,))
    if moment > now + timedelta(seconds=GRANT_TTL_SECONDS):
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the grant's expiry (%s) is further away than the grants' own "
            "upper limit (GRANT_TTL_SECONDS, 24 h; plan 4.3 S2, 5 #60)"
            % (moment,))
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _pr_now(governor, number):
    """The pull request as the code host states it now, or a named refusal."""
    ask = getattr(getattr(governor, "code_host", None), "pr_state", None)
    if not callable(ask):
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.ADAPTER_UNKNOWN,
            "this code host reads no pull request")
    try:
        return ask(int(number))
    except Exception as exc:                   # noqa: BLE001 - unreadable: held
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.ADAPTER_UNKNOWN,
            "the pull request #%s cannot be read (%s)"
            % (number, type(exc).__name__)) from None


def _base_names(governor):
    """`main` and the sprint branches the targets work from (r34)."""
    names = ["main"]
    for document in getattr(governor, "targets", ()) or ():
        if not isinstance(document, Mapping):
            continue
        ref = document.get("base_ref")
        if isinstance(ref, str) and ref.strip():
            names.append(ref.strip())
    return tuple(dict.fromkeys(names))


def _merge_grant(governor, act, item, comment, channel, at, suffix):
    """AUT-1#2: one typed merge grant, scoped to the pull request's own head."""
    import pr_words
    import refusal as bar_refusal
    import refs
    repo = _code_repo(governor)
    number = int(item.get("number") or 0)
    if number <= 0 or str(act.ticket or "") != str(item.get("number") or ""):
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the line names #%s, not this pull request (#%s)"
            % (act.ticket, item.get("number")))
    head, stamp = owner_lines.grant_merge(act.value)
    if head is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "a merge grant names its full head sha and `UNTIL <time with "
            "zone>`; this line does not")
    expires = _merge_expiry(stamp, at)
    view = _pr_now(governor, number)
    if not pr_words.is_open(getattr(view, "state", "")):
        # AK-11: a closed or merged pull request takes no merge, so no grant
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the pull request is %r: a merge grant is issued only while it is "
            "open" % (getattr(view, "state", ""),))
    if str(getattr(view, "head_sha", "") or "") != head:
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the pull request's head is %s now; the line names %s"
            % (getattr(view, "head_sha", ""), head))
    base = str(getattr(view, "base_ref", "") or "")
    try:
        named = refs.declared(base, names=_base_names(governor),
                              call="owner_channel")
    except bar_refusal.BarRefused as exc:
        # AK-3(b): a base the project does not declare is refused **once**, by
        # a documented code -- a code the frozen interface does not know would
        # raise here and leave the comment unread for ever
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the pull request's base %r is not one this project declares (%s)"
            % (base, getattr(exc, "detail", "") or exc)) from None
    except Exception as exc:                   # noqa: BLE001 - named
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge",
            getattr(exc, "code", None) or ifc.REQUEST_INVALID,
            "the pull request's base %r cannot be read (%s)"
            % (base, getattr(exc, "detail", "") or exc)) from None
    if named == "main":
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the pull request's base is main: a merge grant covers a step PR "
            "into a declared integration branch, and main is the owner's own "
            "merge (MRG-5)")
    scope = "merge:%s#%d@%s" % (repo, number, head)
    source = source_of(governor, comment.comment_id, channel)
    register = grant_register.AuthorityRegister(governor.store())
    # AK-2(b): the line is the owner's own ruling of this act, written with the
    # comment's own time, so a store that was restored can show this comment is
    # a new act later than the restore (a grant alone records no ruling, and the
    # register would refuse it as possibly spent before the backup).
    when = _moment(getattr(comment, "at", ""))
    if when is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.ADAPTER_UNKNOWN,
            "comment %s's own time (%r) cannot be read, so the act cannot be "
            "shown to follow a restore"
            % (comment.comment_id, getattr(comment, "at", "")))
    text = "GRANT MERGE #%d %s" % (number, act.value)
    register.record_ruling(ifc.Ruling(
        ruling_id="ruling-" + suffix, kind="grant", text=text,
        text_hash=_hash(text), source_id=source, author_kind="owner",
        created_at=when.strftime("%Y-%m-%dT%H:%M:%S")))
    grant = register.record_grant(ifc.Grant(
        grant_id="grant-" + suffix, scope=scope, state="pending",
        source_id=source, source_kind="owner_comment", expires_at=expires))
    stamp_now = str(at or "")
    if stamp_now.endswith("Z"):
        stamp_now = stamp_now[:-1]
    stamp_now = ledger_module.utc_text(INTERFACE, "grant_merge", "at", stamp_now)
    active = register.activate_grant(grant.grant_id, at=stamp_now)
    return {"done": "grant", "scope": scope, "source": source, "via": "pr",
            "item": item["id"], "state": active.state,
            "expires_at": active.expires_at}


def _withdraw_merge(governor, act, item, comment, channel):
    """AUT-1#2: the owner's WITHDRAW GRANT MERGE ends every live grant of the PR.

    AK-2(b): a grant a restore held (`OUTCOME_UNKNOWN`) is live enough to be
    withdrawn -- the owner's line answers the question the hold asks -- and the
    register's own transition takes it to `revoked`.
    """
    repo = _code_repo(governor)
    number = int(item.get("number") or 0)
    if number <= 0 or str(act.ticket or "") != str(item.get("number") or ""):
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
            "the line names #%s, not this pull request (#%s)"
            % (act.ticket, item.get("number")))
    prefix = "merge:%s#%d@" % (repo, number)
    conn = governor.store().connection()
    rows = [row for row in conn.execute(
        "SELECT id, scope FROM grants WHERE state IN ('active', "
        "'OUTCOME_UNKNOWN') ORDER BY rowid")
        if str(row["scope"]).startswith(prefix)]
    if not rows:
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge", ifc.GRANT_MISSING,
            "no live merge grant for #%d; nothing to withdraw" % (number,))
    source = source_of(governor, comment.comment_id, channel)
    register = grant_register.AuthorityRegister(governor.store())
    ended = []
    for row in rows:
        register.revoke_grant(str(row["id"]),
                              "the owner's WITHDRAW GRANT MERGE line", source)
        ended.append(str(row["id"]))
    return {"done": "grant_withdrawn", "pr": number, "ended": ended,
            "source": source}


# -- applying one act --------------------------------------------------
def _host_edited(governor, item, comment):
    """Did the code host state that this comment was edited after it was written?

    AK-3: the question is asked of the comment itself -- the host's own edit and
    creation stamps (`GitHubHost.comment_edited` / `BitbucketHost.`'s) -- so an
    edit made before the first tick is read as an edit too. The stamps are not on
    the `Comment` this item holds (`interfaces.Comment` carries its creation time
    only), and `_spent_state` sees an edit only after the item has read the text
    once; this call is the one reader of the platform's update stamp. A host that
    states no such stamps answers False (the platform's comments carry none); a
    read that fails holds the line by name.
    """
    if (item.get("channel") or "tracker") != "code_host":
        return False
    host = getattr(governor, "code_host", None)
    if host is None or not hasattr(host, "comment_edited"):
        return False
    try:
        return bool(host.comment_edited(int(item.get("number") or 0),
                                        comment.comment_id))
    except Exception as exc:                   # noqa: BLE001 - held, named
        raise ifc.InterfaceRefused(
            INTERFACE, "grant_merge",
            getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
            "the host cannot say whether comment %s was edited (%s)"
            % (comment.comment_id, str(exc)[:200])) from None


def _apply(governor, act, item, comment, owner, at, *, revision="",
           release=True):
    """One act, one record, with the act's own line as the source (J-3)."""
    channel = item.get("channel") or "tracker"
    suffix = _act_id(comment.comment_id, act, revision)
    # AUT-4/AUT-2: the owner's SCOPE (or WITHDRAW SCOPE) act is the ticket's
    # scope ruling whatever item carried it -- a hold it answered is released
    # AND the ruling is written, in the wording `closure_scope` reads
    scope_done = None
    if act.kind in ("SCOPE", "WITHDRAW"):
        if act.kind == "SCOPE" and not owner_lines.scope_paths(act.value):
            # J-4: an empty path list is no scope, and it is refused by name
            raise ifc.InterfaceRefused(
                INTERFACE, "scope", ifc.REQUEST_INVALID,
                "SCOPE %s names no path: an empty scope is no scope"
                % (act.ticket,))
        source = source_of(governor, comment.comment_id, channel)
        register = grant_register.AuthorityRegister(governor.store())
        text = _scope_line(act)
        ruling = register.record_ruling(ifc.Ruling(
            ruling_id="ruling-" + suffix, kind="scope",
            text=text, text_hash=_hash(text), source_id=source,
            author_kind="owner"))
        scope_done = {"scope_ruling": ruling.ruling_id,
                      "scope_text": text}
    if act.kind in ("GRANT", "WITHDRAW_GRANT"):
        # AUT-1#2: the merge exception is issued on the pull request's own
        # item. An edited comment is no act (the owner writes a new line) --
        # the edit this item saw, or the edit the host's own stamps state --
        # and the line is held to the PR's own head and base in `_merge_grant`.
        if revision or _host_edited(governor, item, comment):
            raise ifc.InterfaceRefused(
                INTERFACE, "grant_merge", ifc.REQUEST_INVALID,
                "an edited comment grants nothing; write the line again in a "
                "new comment")
        if act.kind == "GRANT":
            return _merge_grant(governor, act, item, comment, channel, at,
                                suffix)
        return _withdraw_merge(governor, act, item, comment, channel)
    if item["kind"] == "hold":
        source = source_of(governor, comment.comment_id, channel)
        if not release:
            # AK-5: a scope line before the comment's release line is the ruling
            # it is; the hold itself releases once, on the line that says so.
            done = {"source": source}
            done.update(scope_done or {})
            done.update(done="ruling", state="scope")
            return done
        register = grant_register.AuthorityRegister(governor.store())
        released = register.release_hold(
            item["hold"].hold_id,
            "the owner's %s line, %s" % (act.kind, STATED), source)
        done = {"done": "hold_released", "hold": item["hold"].hold_id,
                "state": getattr(released, "state", "released"),
                "source": source}
        if scope_done:
            done.update(scope_done)
        return done
    if item["kind"] == "incident":
        import incident_close
        closed = incident_close.close_one(
            governor, item["incident"], comment, owner, at)
        return {"done": "incident_closed", "incident": item["incident"],
                "source": "comment:" + str(comment.comment_id), "row": closed}
    source = source_of(governor, comment.comment_id, channel)
    register = grant_register.AuthorityRegister(governor.store())
    scope = str(item.get("scope") or act.ticket)
    action = str(item.get("action") or "done")
    if item["kind"] == "ask" and act.kind == "DONE":
        # AK-6: DONE answers the ask only with the record hash the ask asked
        # for. A line naming another record (or none the ask carries) closes
        # nothing and mints nothing; it is refused by name and for good.
        import done_ask
        record = str(act.value or "")
        asked = str(item.get("record_hash") or "")
        if not asked or record.lower() != asked.lower():
            raise ifc.InterfaceRefused(
                INTERFACE, "done", ifc.REQUEST_INVALID,
                "DONE %s names record %r; the ask asked for %s"
                % (act.ticket, record, asked or "no record at all"))
        # the shape the closure itself asks for: `done_ask.grant_scope`, and the
        # action id its `_spend_grant` consumes
        scope = done_ask.grant_scope(str(act.ticket), record,
                                     int(item.get("occurrence") or 1))
        action = "done:%s:%s" % (act.ticket, record[:12])
    done = {"scope": scope, "source": source, "via": item["kind"],
            "item": item["id"], "action": action}
    if scope_done:
        done.update(done="ruling", state="scope", **scope_done)
    elif item["kind"] in ("ask", "pr"):
        grant = register.record_grant(ifc.Grant(
            grant_id="grant-" + suffix, scope=scope,
            state="pending", source_id=source, source_kind="owner_comment",
            expires_at=_expiry(at), action_id=action))
        active = register.activate_grant(grant.grant_id)
        done.update(done="grant", state=active.state,
                    expires_at=active.expires_at)
    else:
        text = act.value or act.kind
        ruling = register.record_ruling(ifc.Ruling(
            ruling_id="ruling-" + suffix, kind=act.kind,
            text=text, text_hash=_hash(text), source_id=source,
            author_kind="owner"))
        done.update(done="ruling", state=ruling.kind)
    if item["kind"] == "ask" and act.kind not in ("SCOPE", "WITHDRAW"):
        # J-5: a SCOPE line on an ask is the ticket's scope, never a DONE; the
        # question stays open until the owner answers the question itself
        _answer_ask(governor, item, comment, at)
    return done


def _answer_ask(governor, item, comment, at):
    """The ask is answered once, keyed by its **question**, not by its ticket."""
    store = governor.store()
    conn = store.connection()
    question = str(item.get("question") or item.get("id") or "")
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id="answer:%s:%s" % (question or "one",
                                       str(comment.comment_id)),
            kind="note", entity_type="answer", entity_id=question, at=at,
            payload={"question": question,
                     "subject": str(item.get("subject") or ""),
                     "by": "owner channel",
                     "comment_id": str(comment.comment_id)}),
            store.current_revision(conn, "answer", question))


def _lines_for(item):
    """Exactly the lines this item will take — what its page may offer."""
    if item["kind"] == "ask":
        return (["DONE " + str(item.get("subject") or "<ticket>") + " "
                 + str(item.get("record_hash"))]
                if item.get("record_hash") else [])
    if item["kind"] == "incident":
        return ["CLOSE " + str(item.get("subject") or "<incident id>")]
    if item["kind"] == "scope":
        return ["SCOPE " + str(item.get("subject") or "<ticket>")
                + ": <path>[, <path>]",
                "WITHDRAW SCOPE " + str(item.get("subject") or "<ticket>")]
    if item["kind"] == "pr":
        number = item.get("number") or "<n>"
        return ["GRANT MERGE #%s <full head sha> UNTIL <time with zone>"
                % (number,),
                "WITHDRAW GRANT MERGE #%s" % (number,)]
    return ["GO " + str(item.get("subject") or "<ticket>")]


def _tell(governor, item, text, key, at):
    """One short answer on the item's own thread, written once by its key."""
    ticket = str(item["ticket"])
    marker = "bvh:ownerchan:%s:%s" % (item["id"], key)
    body = "%s\n\n%s\n\n%s" % (text, STATED, marker)
    try:
        delivery = governor.tracker.comment(ticket, body, marker)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        return {"state": "refused",
               "code": getattr(exc, "code", None) or type(exc).__name__,
               "detail": str(exc)[:200]}
    return {"state": "told",
            "comment_id": str(getattr(delivery, "remote_id", "") or "")}


# -- the stage ---------------------------------------------------------
def _write_page(governor, item, at):
    """One comment per item, through the gate: what is asked and the line."""
    import pages
    text = item.get("page_text") or (
        "This item waits for your word. To answer write one line: %s."
        % ", ".join(one + " ..." for one in _lines_for(item)))
    parts = item.get("page_parts") or [(item["kind"],
                                        str(item.get("question")
                                            or item.get("subject")))]
    try:
        key = pages.key_for(item.get("code") or "hold",
                            pages.digest_of(list(parts)))
    except Exception:                          # noqa: BLE001 - no key, no page
        return {"state": "refused", "code": "request_invalid"}
    body = "%s\n\n%s\n\n%s" % (text, STATED, key)
    try:
        delivery = governor.tracker.comment(str(item["ticket"]), body, key)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        return {"state": "refused",
               "code": getattr(exc, "code", None) or type(exc).__name__}
    comment_id = str(getattr(delivery, "remote_id", "") or "")
    if comment_id:
        store = governor.store()
        conn = store.connection()
        try:
            with store.unit(conn):
                store.append(conn, ifc.Event(
                    event_id="page:%s" % key, kind="page", entity_type="page",
                    entity_id=key, at=at,
                    payload={"ticket": str(item["ticket"]), "comment_id":
                             comment_id, "remote_id": comment_id,
                             "code": item.get("code") or "hold",
                             "text_hash": _hash(body), "at": at}), 0)
        except Exception:                      # noqa: BLE001 - the page is recorded
            pass
    return {"state": "delivered", "comment_id": comment_id}


def _page_answer(governor, item, note, report, at, code):
    """One page per answer the owner channel would not take: relayed or refused.

    The condition is the **comment** (the channel and the ticket beside it), so
    one comment earns one page however many ticks -- or items: a hold and the
    ticket's own scope reader -- read it; the ledger's own key is what stops the
    second (READ7-B), and the same tick's own list stops the second item's copy.
    """
    if report is None:
        return None
    import dispatch
    import pages as pages_module
    comment = str(note.get("comment_id") or "")
    if not comment:
        return None
    parts = [("channel", str(item.get("channel") or "tracker")),
             ("ticket", str(item.get("ticket") or "")), ("comment", comment)]
    try:
        key = pages_module.key_for(code, pages_module.digest_of(parts))
    except Exception:                          # noqa: BLE001 - no key, no skip
        key = ""
    if key:
        for one in report.pages or ():
            if str(one.get("key")) == key:
                return one        # this tick already answered this comment
    return dispatch.page_condition(
        governor, report, code, parts,
        "The owner channel read a comment it did not take (%s): %s. Nothing "
        "follows from it; the owner answers the item's page itself."
        % (note.get("code") or note.get("why") or "", (note.get("detail") or
                                                       "")[:300]), at)


def stage(governor, at=None, report=None):
    """Read every item's new comments once; the owner's act is the one act."""
    at = at or governor.now()
    tracker_owner, code_owner, _kind, _host = accounts(governor)
    cursor = _cursor(governor)
    spent = _used(governor)
    own_ids = _own_comments(governor)
    answer = {"state": "read", "items": 0, "acts": [], "unclear": [],
              "relayed": [], "refused": [], "told": [], "waiting": [],
              "paged": [], "channels": {}, "edited": [], "why": None}
    states = {channel: channel_state(governor, channel)
              for channel in ("tracker", "code_host")}
    answer["channels"] = states
    if not tracker_owner and not code_owner:
        answer.update(state="not_configured",
                      why="no owner named: a tracker comment needs "
                          "`tracker.owner`, a code-host comment `code.owner`")
        _figure(governor, at, None, answer["why"])
        return answer
    # a channel with no item at all is not judged: nothing can be taken from it
    # either way, and the figure says so beside the channels it did judge
    # only a channel with an item **waiting for an owner act** is judged: nothing
    # written yet means nothing to compare, which is no fault; an item whose page
    # is out and whose account cannot be read is the fault this names.
    judged = {item.get("channel") or "tracker" for item in items_of(governor)
              if item.get("kind") != "unreadable" and item.get("floor")}
    _figure(governor, at, (tracker_owner, code_owner), None,
            {name: state for name, state in states.items() if name in judged})
    items = items_of(governor)
    # J-5/W-3: a ticket the governor watches is read for SCOPE even with no
    # item; only a tracker item that takes SCOPE is that ticket's reader
    items = items + _scope_items(
        governor, {str(item.get("ticket") or "") for item in items
                   if _scope_reader_covers(item)})
    store = governor.store()
    conn = store.connection()
    threads = {}
    for item in items:
        if item["kind"] == "unreadable":
            answer["refused"].append({"item": item["id"], "code": "unreadable",
                                      "detail": item.get("why")})
            continue
        answer["items"] += 1
        channel = item.get("channel") or "tracker"
        owner = tracker_owner if channel == "tracker" else code_owner
        state = states.get(channel)
        if not owner or state != "ok":
            answer["refused"].append(
                {"item": item["id"], "code": state or "not_configured",
                 "detail": "nothing is taken from the %s channel: %s"
                           % (channel, state)})
            if item.get("floor") is None:
                paged = _write_page(governor, item, at)
                answer["paged"].append(dict(paged, item=item["id"]))
            continue
        if item.get("floor") is None:
            if item["kind"] == "ask":
                # J-b owns the ask: `done_page` is the one question, and this
                # stage writes no page for an ask at all
                answer["waiting"].append(
                    {"item": item["id"], "code": "done_page_called_by_closing",
                     "detail": "the ask's page is done_page, called by "
                               "gov/closing.py"})
                continue
            paged = _write_page(governor, item, at)
            answer["paged"].append(dict(paged, item=item["id"]))
            if paged.get("state") != "delivered":
                answer["refused"].append(
                    {"item": item["id"], "code": paged.get("code"),
                     "detail": "the page was not written"})
            continue
        key = (channel, item.get("number") or item["ticket"])
        if key not in threads:
            try:
                threads[key] = _thread(governor, item)
            except Exception as exc:           # noqa: BLE001 - transient or not
                threads[key] = exc
        thread = threads[key]
        if isinstance(thread, Exception):
            answer["refused"].append({"item": item["id"], "code":
                                      getattr(thread, "code", None)
                                      or type(thread).__name__,
                                      "detail": str(thread)[:200]})
            continue
        new = _after_floor(thread, item.get("floor"))
        if new is None:
            answer["waiting"].append({"item": item["id"], "code": "no_page",
                                      "detail": "the item's own page is not in "
                                                "its thread"})
            continue
        read = dict(cursor.get(item["id"]) or {})
        acted, said, clear, relayed, refused = [], [], [], [], []
        dirty = False
        for comment in new:
            comment_id = getattr(comment, "comment_id", None)
            if not comment_id:
                continue
            comment_id = str(comment_id)
            if _is_ours(comment, own_ids, owner):
                continue                       # the governor's own words
            try:
                text = tracker_text.flatten(getattr(comment, "body", "") or "")
            except tracker_text.UnreadableText as exc:
                # J-6: a text this reader cannot flatten is named and held; it
                # never aborts the tick
                note = {"item": item["id"], "comment_id": comment_id,
                        "code": "unreadable_text",
                        "detail": "the comment's text cannot be flattened (%s)"
                                  % getattr(exc, "node_type", "")}
                answer["refused"].append(note)
                refused.append(note)
                _page_answer(governor, item, note, report, at,
                             "owner_unreadable")
                continue
            digest = _hash(text)
            if read.get(comment_id) == digest:
                continue
            author = getattr(comment, "author_id", "") or ""
            acts = owner_lines.acts_in(comment, author_id=owner)
            spent_state, keys = _spent_state(comment_id, acts, digest, spent,
                                              read.get(comment_id))
            if acts and spent_state == "spent":
                read[comment_id] = digest
                dirty = True
                continue
            edited = bool(acts) and spent_state == "edited"
            if not acts:
                if author != owner and owner_lines.acts_in_text(text,
                                                                whole=False):
                    note = {"item": item["id"], "comment_id": comment_id,
                            "author": author}
                    answer["relayed"].append(note)
                    relayed.append(note)
                    _page_answer(governor, item, note, report, at,
                                 "owner_relayed")
                elif author == owner:
                    lines = _lines_for(item)
                    note = {"item": item["id"], "comment_id": comment_id,
                            "why": "the comment is not one whole act line",
                            "possible": lines}
                    answer["unclear"].append(note)
                    clear.append(note)
                    # W-5(b): a watched ticket is the owner's conversation too;
                    # prose there answers nothing, so nothing answers it
                    if item["kind"] != "scope":
                        told = _tell(governor, item, "Your comment was read and "
                                     "is not one act line. For this item write "
                                     "one of: "
                                     + ", ".join(one + " ..." for one in lines)
                                     + ".", "unclear:" + comment_id, at)
                        if told.get("state") == "told":
                            answer["told"].append(told)
                read[comment_id] = digest
                dirty = True
                continue
            pairs = [(act, release) for act, release in
                     _acts_to_apply(acts, item["kind"])
                     if act.kind not in OPERATOR_KINDS + ("DIRECTIVE",)]
            # W-3: an act this item cannot take but the ticket's scope reader
            # does (a SCOPE on an incident's page) is left alone, not refused
            pairs = [(act, release) for act, release in pairs
                     if not _left_to_the_scope_reader(act, item)]
            kept = [act for act, _release in pairs]
            if not kept:
                continue               # no act for this item: no error, no answer
            # AK-5: the hold's one answer covers the comment's other release and
            # scope lines; they are spent with it (below)
            folded = _folded_acts(acts, item, pairs) if item["kind"] == "hold"                 else []
            bad = [act for act in kept if not _answers(act, item)]
            if bad:
                # J-3: all acts of one comment together or none -- one act for
                # another item refuses the whole comment, and nothing is spent
                act = bad[0]
                note = {"item": item["id"], "comment_id": comment_id,
                        "code": "act_not_for_this_item",
                        "detail": "%s %r is not this item's %r"
                                  % (act.kind, act.ticket,
                                     item.get("subject"))}
                answer["refused"].append(note)
                refused.append(note)
                _page_answer(governor, item, note, report, at,
                             "owner_refused")
                read[comment_id] = digest
                dirty = True
                continue
            revision = "-" + digest[:8] if edited else ""
            pending_read = dict(read)
            pending_read[comment_id] = digest
            pending_acted = list(acted)
            pending_said = list(said)
            dones = []
            try:
                with store.unit(conn):
                    dones = [_apply(governor, act, item, comment, owner, at,
                                    revision=revision, release=release)
                             for act, release in pairs]
                    for act, done in zip(kept, dones):
                        done["comment_id"] = comment_id
                        done["line"] = act.line
                        pending_said.append(done)
                    for act in kept + folded:
                        pending_acted.append(_act_key(comment_id, act, digest))
                    _record(governor, item, at,
                            {"seen": pending_read, "acted": pending_acted,
                             "acts": pending_said, "unclear": clear,
                             "relayed": relayed, "refused": refused})
            except Exception as exc:           # noqa: BLE001 - final or transient
                code = getattr(exc, "code", None) or type(exc).__name__
                note = {"item": item["id"], "comment_id": comment_id,
                        "code": code, "detail": str(exc)[:300]}
                answer["refused"].append(note)
                refused.append(note)
                _page_answer(governor, item, note, report, at,
                             "owner_refused")
                if code in FINAL:
                    read[comment_id] = digest   # spent for good
                    dirty = True
                continue                # transient: the next tick retries
            read = pending_read
            acted = pending_acted
            said = pending_said
            dirty = False
            for act, done in zip(kept, dones):
                answer["acts"].append(done)
            for act in kept + folded:
                spent.add(_act_key(comment_id, act, digest))
            if edited:
                # J-6: the edited act is a new act, and it is named
                note = {"item": item["id"], "comment_id": comment_id,
                        "code": "owner_comment_edited",
                        "detail": "the edited text is read as a new act, on its "
                                  "own line id",
                        "acts": [act.kind for act in kept]}
                answer["edited"].append(note)
                _page_answer(governor, item, note, report, at,
                             "owner_comment_edited")
            told = _tell(governor, item, "Recorded: %s, comment %s. "
                         "Nothing else follows from one comment."
                         % (", ".join(str(done.get("done")) for done in dones),
                            comment_id), comment_id, at)
            if told.get("state") == "told":
                answer["told"].append(told)
        if dirty:
            _record(governor, item, at, {"seen": read, "acted": acted,
                                         "acts": said, "unclear": clear,
                                         "relayed": relayed, "refused": refused})
    return answer
