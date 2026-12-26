#!/usr/bin/env python3
"""owner_channel — the owner's comment is the one act, read by the governor (AUT-2).

AUT-2: *the owner channel is a tracker or PR comment authored by the owner's
account id; transcripts never count.* Until this module nothing in the tree turned
such a comment into a ruling, a grant, a hold release or a close, so an
exception-gated action refused for ever and no alarm could fire (judge/a AUT-2).

One tick, one read, one act:

  1. **The items the governor itself opened.** Its holds (AUT-1 R8), its asks, and
     the pages it wrote for open incidents. Each item names one ticket to read
     and one exact subject: the hold's ticket, the ask's ticket, the incident's
     page. A comment on another ticket is not an answer to this item.
  2. **New comments only.** Each item's reading is kept in the ledger
     (`owner_channel` events): the comment ids read and the hash of each body, so
     a second tick reads nothing twice and an **edited** comment is noticed as new
     content of an old id.
  3. **Whose words.** The comment's author is compared with the project's
     `code.owner` — an account id, never a display name. A comment by anyone else
     is data; if it carries act-shaped text it is recorded `relayed` with its
     author, and it approves nothing (AUT-2 R23).
  4. **The wording.** `owner_lines.acts_in` reads the act: the whole comment is
     act lines, nothing else. A prose comment on an item is recorded `unclear` —
     the item stays unanswered and nothing is guessed.
  5. **Bound and once.** The act must name the item's own subject and be one the
     item accepts. Then one record is made with the comment id as its source:
     `release_hold` for a hold, `record_ruling` or `record_grant` +
     `activate_grant` for an ask, and the incident close for a page. The comment
     id is kept in the item's cursor, so one comment serves one item once.

Under one login the author cannot be proven, only read (3.1); every record says
**stated, not proven**, and the comment id is what an auditor follows.

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(_HERE)):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import grant_register  # noqa: E402
import incidents_store  # noqa: E402
import interfaces as ifc  # noqa: E402
import owner_lines  # noqa: E402

INTERFACE = "OwnerChannel"
EVENT = "owner_channel"
STATED = "stated, not proven, under one login"
#: What each act answers, by item kind. A kind absent here is not an answer.
ACTS = {
    "GO": ("hold", "ask"),
    "LAND": ("hold", "ask", "pr"),
    "SCOPE": ("ask", "pr"),
    "WAIVE": ("ask", "pr"),
    "DONE": ("ask", "pr"),
    "CLOSE": ("incident",),
}
GRANTS = ("SCOPE", "WAIVE")
RULINGS = ("GO", "LAND", "DONE")


#: The tracker kinds whose comments have a platform source form (AUT-2). A
#: fixture tracker has none, and a fixture approves nothing.
HOSTS = {"jira": "jira", "bitbucket": "bitbucket", "github": "github"}
COMMENT_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)


def source_of(governor, comment_id):
    """`<host>:comment:<id>`, the register's one form, or a named refusal."""
    try:
        import wiring
        project = wiring.project_of(governor)
        import project_config
        kind = project_config.kind_of(project.config)
    except Exception:                          # noqa: BLE001 - no project, no host
        kind = ""
    host = HOSTS.get(kind)
    if host is None:
        raise ifc.InterfaceRefused(
            INTERFACE, "source_of", ifc.ARGUMENT_MISSING,
            "a %r tracker has no platform comment id: only jira, bitbucket and "
            "github comments are the owner's channel" % (kind or "no",))
    text = str(comment_id)
    if not COMMENT_ID.fullmatch(text):
        raise ifc.InterfaceRefused(
            INTERFACE, "source_of", ifc.ARGUMENT_MISSING,
            "%r is not a platform comment id (a positive whole number)" % (text,))
    return "%s:comment:%s" % (host, text)


def owner_of(governor):
    """The account the project names as its owner, or "" when it names none."""
    try:
        import wiring
        project = wiring.project_of(governor)
    except Exception:                          # noqa: BLE001 - no project, no owner
        return ""
    config = getattr(project, "config", None) or {}
    code = config.get("code") if isinstance(config, Mapping) else None
    owner = code.get("owner") if isinstance(code, Mapping) else None
    return owner.strip() if isinstance(owner, str) else ""


def _hash(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _cursor(governor):
    """Every item's reading so far: item id -> {"seen": {comment: hash}}."""
    conn = governor.store().connection()
    kept = {}
    for row in conn.execute("SELECT entity_id, payload FROM events WHERE "
                            "entity_type=? ORDER BY seq", (EVENT,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and isinstance(body.get("seen"), dict):
            kept[row["entity_id"]] = dict(body["seen"])
    return kept


def _used(governor):
    """The comment ids already spent on any item: one comment, one act, for ever."""
    conn = governor.store().connection()
    spent = set()
    for row in conn.execute("SELECT payload FROM events WHERE entity_type=?",
                            (EVENT,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        for one in (body.get("acted") or ()) if isinstance(body, dict) else ():
            spent.add(str(one))
    return spent


def _record(governor, item, at, body):
    """One event per item read: what it saw, what it did, what it refused."""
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


def items_of(governor):
    """The items the governor itself opened, each with the ticket it is read on."""
    out = []
    page = governor.config.get("page_ticket")
    try:
        register = grant_register.AuthorityRegister(governor.store())
        holds = list(register.holds() or ())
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
        out.append({"id": "hold:" + str(hold.hold_id), "kind": "hold",
                    "ticket": ticket or page, "subject": ticket or scope,
                    "scope": scope, "hold": hold})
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
        out.append({"id": "incident:" + str(row["id"]), "kind": "incident",
                    "ticket": page, "subject": str(row["id"]),
                    "incident": str(row["id"])})
    out.extend(ask_items(governor))
    out.extend(pr_items(governor))
    return [item for item in out if item.get("ticket")]


def ask_items(governor):
    """The asks this governor put to the owner and no answer closes yet."""
    conn = governor.store().connection()
    asked, answered = {}, set()
    for row in conn.execute("SELECT entity_id, payload, at FROM events WHERE "
                            "entity_type='ask' ORDER BY seq"):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        subject = str((body or {}).get("subject") or row["entity_id"] or "")
        if subject:
            asked[subject] = {"at": row["at"], "question": body}
    for row in conn.execute("SELECT entity_id FROM events WHERE "
                            "entity_type='answer'"):
        answered.add(str(row["entity_id"]))
    out = []
    for subject in sorted(asked):
        if subject in answered:
            continue
        out.append({"id": "ask:" + subject, "kind": "ask", "ticket": subject,
                    "subject": subject, "scope": subject})
    return out


def pr_items(governor):
    """The pull requests this governor opened, where the host can read their
    comments; a host that cannot is one named row, never a silent skip."""
    conn = governor.store().connection()
    out = []
    try:
        rows = conn.execute(
            "SELECT i.target, i.ticket_key, r.remote_id FROM "
            "remote_write_intents i JOIN remote_write_results r ON "
            "r.intent_id = i.intent_id WHERE i.kind='pr_open' AND "
            "i.state='CONFIRMED'").fetchall()
    except Exception as exc:                   # noqa: BLE001 - named, not skipped
        return [{"id": "prs", "kind": "unreadable", "ticket": None,
                 "why": "%s: %s" % (type(exc).__name__, str(exc)[:160])}]
    for row in rows:
        ticket = str(row["ticket_key"] or "")
        number = str(row["remote_id"] or "")
        if not ticket or not number.isdigit():
            continue
        out.append({"id": "pr:" + number, "kind": "pr", "ticket": ticket,
                    "subject": ticket, "scope": ticket, "number": int(number)})
    return out


def _answers(act, item):
    """Is this act an answer to this item, for this exact subject?"""
    if act.kind not in ACTS or item["kind"] not in ACTS[act.kind]:
        return False
    return str(act.ticket or "") == str(item.get("subject") or "")


def _apply(governor, act, item, comment, owner, at):
    """One act, one record, with the comment id as the source.

    The source is the platform form (`jira:comment:1001`) for the register, which
    refuses any other shape; the incident store keeps the comment's own id, which
    is what its close records.
    """
    if item["kind"] == "hold":
        source = source_of(governor, comment.comment_id)
        register = grant_register.AuthorityRegister(governor.store())
        released = register.release_hold(
            item["hold"].hold_id,
            "the owner's %s line, %s" % (act.kind, STATED), source)
        return {"done": "hold_released", "hold": item["hold"].hold_id,
                "state": getattr(released, "state", "released"),
                "source": source}
    if item["kind"] == "incident":
        import incident_close
        closed = incident_close.close_one(
            governor, item["incident"], comment, owner, at)
        return {"done": "incident_closed", "incident": item["incident"],
                "source": "comment:" + str(comment.comment_id), "row": closed}
    if item["kind"] in ("ask", "pr"):
        source = source_of(governor, comment.comment_id)
        register = grant_register.AuthorityRegister(governor.store())
        scope = item.get("scope") or act.ticket
        done = {"scope": scope, "source": source, "via": item["kind"],
                "item": item["id"]}
        if act.kind in GRANTS:
            grant = register.record_grant(ifc.Grant(
                grant_id="grant-" + str(comment.comment_id),
                scope=scope, state="pending", source_id=source,
                source_kind="owner_comment"))
            active = register.activate_grant(grant.grant_id)
            done.update(done="grant", state=active.state)
        else:
            text = act.value or act.kind
            ruling = register.record_ruling(ifc.Ruling(
                ruling_id="ruling-" + str(comment.comment_id), kind=act.kind,
                text=text, text_hash=_hash(text), source_id=source,
                author_kind="owner"))
            done.update(done="ruling", state=ruling.kind)
        if item["kind"] == "ask":
            _answer_ask(governor, item, comment, at)
        return done
    return {"done": "none", "why": "%r answers no item of this kind"
                                   % (act.kind,)}


def _answer_ask(governor, item, comment, at):
    """The ask is answered: one event, so it stops being open."""
    store = governor.store()
    conn = store.connection()
    subject = str(item.get("subject") or "")
    with store.unit(conn):
        store.append(conn, ifc.Event(
            event_id="answer:%s:%s" % (subject or "one",
                                       str(comment.comment_id)),
            kind="note", entity_type="answer", entity_id=subject, at=at,
            payload={"subject": subject, "by": "owner channel",
                     "comment_id": str(comment.comment_id)}),
            store.current_revision(conn, "answer", subject))


def stage(governor, at=None):
    """Read every item's new comments once; the owner's act is the one act."""
    at = at or governor.now()
    owner = owner_of(governor)
    cursor = _cursor(governor)
    spent = _used(governor)
    answer = {"state": "read", "items": 0, "acts": [], "unclear": [],
              "relayed": [], "refused": [], "why": None}
    if not owner:
        answer.update(state="not_configured",
                      why="no code.owner: without it a lane or an agent could "
                          "write the owner's act")
        return answer
    seen_tickets = {}
    for item in items_of(governor):
        if item["kind"] == "unreadable":
            answer["refused"].append({"item": item["id"], "code": "unreadable",
                                      "detail": item.get("why")})
            continue
        answer["items"] += 1
        ticket = str(item["ticket"])
        if ticket not in seen_tickets:
            try:
                seen_tickets[ticket] = list(
                    governor.tracker.read_comments(ticket) or ())
            except ifc.InterfaceRefused as exc:
                seen_tickets[ticket] = exc
        comments = seen_tickets[ticket]
        if isinstance(comments, Exception):
            answer["refused"].append({"item": item["id"], "code": "unreadable",
                                      "detail": str(comments)[:200]})
            continue
        read = dict(cursor.get(item["id"]) or {})
        acted, said, clear, relayed, refused = [], [], [], [], []
        for comment in comments:
            comment_id = getattr(comment, "comment_id", None)
            if not comment_id:
                continue
            body = getattr(comment, "body", "") or ""
            digest = _hash(body)
            if read.get(str(comment_id)) == digest:
                continue                      # read before, unchanged
            read[str(comment_id)] = digest    # an edit arrives as new content
            if str(comment_id) in spent:
                continue                      # one comment serves one act
            author = getattr(comment, "author_id", "") or ""
            acts = owner_lines.acts_in(comment, author_id=owner)
            if not acts:
                if author != owner and owner_lines.acts_in_text(
                        body, whole=False):
                    note = {"item": item["id"], "comment_id": str(comment_id),
                            "author": author}
                    answer["relayed"].append(note)
                    relayed.append(note)
                elif author == owner:
                    note = {"item": item["id"], "comment_id": str(comment_id),
                            "why": "the comment is not one whole act line"}
                    answer["unclear"].append(note)
                    clear.append(note)
                continue
            for act in acts:
                if not _answers(act, item):
                    note = {"item": item["id"], "comment_id": str(comment_id),
                            "code": "act_not_for_this_item",
                            "detail": "%s %r is not this item's %r"
                                      % (act.kind, act.ticket,
                                         item.get("subject"))}
                    answer["refused"].append(note)
                    refused.append(note)
                    continue
                try:
                    done = _apply(governor, act, item, comment, owner, at)
                except Exception as exc:       # noqa: BLE001 - one named refusal
                    note = {"item": item["id"], "comment_id": str(comment_id),
                            "code": getattr(exc, "code", None)
                                    or type(exc).__name__,
                            "detail": str(exc)[:300]}
                    answer["refused"].append(note)
                    refused.append(note)
                    continue
                done["comment_id"] = str(comment_id)
                answer["acts"].append(done)
                said.append(done)
                acted.append(str(comment_id))
        _record(governor, item, at, {"seen": read, "acted": acted,
                                     "acts": said, "unclear": clear,
                                     "relayed": relayed, "refused": refused})
    return answer
