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
     governor opened, and the expiry is the plan's default (24 h); one use; an
     act for ticket A never allows more than that item named, and a WAIVE of a
     member the ask did not name is refused.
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
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(_HERE)):
    if str(_path) not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import incidents_store  # noqa: E402
import interfaces as ifc  # noqa: E402
import owner_lines  # noqa: E402

INTERFACE = "OwnerChannel"
EVENT = "owner_channel"
FIGURE = "owner_account"
STATED = "stated, not proven, under one login"
#: What each act answers, by item kind. A kind absent here is not an answer.
ACTS = {
    "GO": ("hold", "ask", "pr"),
    "LAND": ("hold", "ask", "pr"),
    "SCOPE": ("ask", "pr"),
    "WAIVE": ("ask", "pr"),
    "DONE": ("ask", "pr"),
    "CLOSE": ("incident",),
}
GRANTS = ("SCOPE", "WAIVE")
#: The plan's default for a grant (AUT-1's 24 h grant); the owner's line names
#: no expiry, so this is the one number a grant gets.
GRANT_TTL_SECONDS = 24 * 60 * 60
#: The tracker kinds whose comments have a platform source form (AUT-2).
HOSTS = {"jira": "jira", "bitbucket": "bitbucket", "github": "github"}
COMMENT_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)
#: A refusal the register or the store hands back for good: the same comment
#: would earn it again, so the word is spent. Anything else is transient.
FINAL = tuple(ifc.CODES)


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


def _figure(governor, at, configured, why):
    """The accounts, written **when they change** — the doctor reads the newest."""
    conn = governor.store().connection()
    body = {"state": "configured" if configured else "not_configured",
            "tracker_owner": configured[0] if configured else "",
            "code_owner": configured[1] if configured else "",
            "why": why}
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? "
                       "ORDER BY seq DESC LIMIT 1", (FIGURE,)).fetchone()
    if row is not None:
        try:
            last = json.loads(row[0] or "{}")
        except ValueError:
            last = {}
        if isinstance(last, dict) and all(last.get(k) == body.get(k) for k in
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
def _page_comment(governor, parts):
    """The comment id of the page for one condition, or None when unwritten."""
    import pages
    try:
        key = pages.key_for("open_incident", pages.digest_of(list(parts)))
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


def items_of(governor):
    """The items the governor itself opened, each with its page and its floor.

    `floor` is the platform comment id the item's own exchange started at: the
    governor's page for an incident, the owner's placing line for a hold, the PR
    itself for a pull request. `None` means nothing can answer this item yet.
    """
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
        placed = str(getattr(hold, "source_id", "") or "")
        floor = placed.rsplit(":", 1)[-1] if COMMENT_ID.fullmatch(
            placed.rsplit(":", 1)[-1] if placed else "") else None
        out.append({"id": "hold:" + str(hold.hold_id), "kind": "hold",
                    "ticket": ticket or page, "subject": ticket or scope,
                    "scope": scope, "hold": hold, "floor": floor,
                    "channel": "tracker"})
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
        floor = _page_comment(governor, [("incident", str(row["id"]))]
                              + ([("lane", lane)] if lane else []))
        out.append({"id": "incident:" + str(row["id"]), "kind": "incident",
                    "ticket": page, "subject": str(row["id"]),
                    "incident": str(row["id"]), "floor": floor,
                    "channel": "tracker"})
    out.extend(ask_items(governor))
    out.extend(pr_items(governor))
    return [item for item in out if item.get("ticket")]


def ask_items(governor):
    """The asks the governor put to the owner and no answer closes yet.

    An ask has no comment of its own on this base (nothing pages it), so it
    carries no floor and nothing can answer it; the answer names that.
    """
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
            asked[subject] = body or {}
    for row in conn.execute("SELECT entity_id FROM events WHERE "
                            "entity_type='answer'"):
        answered.add(str(row["entity_id"]))
    out = []
    for subject in sorted(asked):
        if subject in answered:
            continue
        body = asked[subject]
        out.append({"id": "ask:" + subject, "kind": "ask", "ticket": subject,
                    "subject": subject, "scope": subject, "floor": None,
                    "action": str(body.get("action") or "done"),
                    "options": list(body.get("options") or ()),
                    "channel": "tracker"})
    return out


def pr_items(governor):
    """The pull requests this governor opened: the PR is its own floor."""
    conn = governor.store().connection()
    try:
        rows = conn.execute(
            "SELECT i.ticket_key, r.remote_id FROM remote_write_intents i JOIN "
            "remote_write_results r ON r.intent_id = i.intent_id WHERE "
            "i.kind='pr_open' AND i.state='CONFIRMED'").fetchall()
    except Exception as exc:                   # noqa: BLE001 - named, not skipped
        return [{"id": "prs", "kind": "unreadable", "ticket": None,
                 "why": "%s: %s" % (type(exc).__name__, str(exc)[:160])}]
    out = []
    for row in rows:
        ticket = str(row["ticket_key"] or "")
        number = str(row["remote_id"] or "")
        if not ticket or not number.isdigit():
            continue
        out.append({"id": "pr:" + number, "kind": "pr", "ticket": ticket,
                    "subject": ticket, "scope": ticket, "number": int(number),
                    "action": "merge", "options": (), "floor": "",
                    "channel": "code_host"})
    return out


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
    if str(act.ticket or "") != str(item.get("subject") or ""):
        return False
    if act.kind == "WAIVE":
        options = [str(one) for one in (item.get("options") or ())]
        if options and str(act.value or "") not in options:
            return False                   # a member the ask never named
    return True


def _expiry(at):
    stamp = at if isinstance(at, datetime) else None
    if stamp is None:
        try:
            stamp = datetime.strptime(str(at)[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            stamp = datetime.now(timezone.utc).replace(tzinfo=None)
    return (stamp + timedelta(seconds=GRANT_TTL_SECONDS)).strftime(
        "%Y-%m-%dT%H:%M:%S")


# -- applying one act --------------------------------------------------
def _apply(governor, act, item, comment, owner, at):
    """One act, one record, with the comment id as the source."""
    channel = item.get("channel") or "tracker"
    if item["kind"] == "hold":
        source = source_of(governor, comment.comment_id, channel)
        released = grant_register.AuthorityRegister(governor.store()).release_hold(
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
    source = source_of(governor, comment.comment_id, channel)
    register = grant_register.AuthorityRegister(governor.store())
    scope = str(item.get("scope") or act.ticket)
    action = str(item.get("action") or "done")
    done = {"scope": scope, "source": source, "via": item["kind"],
            "item": item["id"], "action": action}
    if act.kind in GRANTS:
        grant = register.record_grant(ifc.Grant(
            grant_id="grant-" + str(comment.comment_id), scope=scope,
            state="pending", source_id=source, source_kind="owner_comment",
            expires_at=_expiry(at), action_id=action))
        active = register.activate_grant(grant.grant_id)
        done.update(done="grant", state=active.state,
                    expires_at=active.expires_at)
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


def _answer_ask(governor, item, comment, at):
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


def _lines_for(item):
    """The act lines this item accepts, for an answer that could not read one."""
    out = []
    for kind, kinds in ACTS.items():
        if item["kind"] in kinds:
            out.append(kind)
    return out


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
def stage(governor, at=None):
    """Read every item's new comments once; the owner's act is the one act."""
    at = at or governor.now()
    tracker_owner, code_owner, _kind, _host = accounts(governor)
    cursor = _cursor(governor)
    spent = _used(governor)
    answer = {"state": "read", "items": 0, "acts": [], "unclear": [],
              "relayed": [], "refused": [], "told": [], "waiting": [],
              "why": None}
    if not tracker_owner and not code_owner:
        answer.update(state="not_configured",
                      why="no owner named: a tracker comment needs "
                          "`tracker.owner`, a code-host comment `code.owner`, "
                          "and one name for both would match the wrong account")
        _figure(governor, at, None, answer["why"])
        return answer
    if tracker_owner and code_owner:
        _figure(governor, at, (tracker_owner, code_owner), None)
    else:
        _figure(governor, at, None,
                "no tracker.owner: a tracker comment has no account to match"
                if not tracker_owner else
                "no code.owner: a code-host comment has no account to match")
    threads = {}
    for item in items_of(governor):
        if item["kind"] == "unreadable":
            answer["refused"].append({"item": item["id"], "code": "unreadable",
                                      "detail": item.get("why")})
            continue
        answer["items"] += 1
        owner = tracker_owner if item.get("channel") == "tracker" else code_owner
        if not owner:
            note = {"item": item["id"], "code": "not_configured",
                    "detail": "no owner for the %s channel" % item["kind"]}
            answer["refused"].append(note)
            continue
        key = (item.get("channel"), item.get("number") or item["ticket"])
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
            note = {"item": item["id"], "code": "no_page",
                    "detail": "nothing the governor wrote yet can be answered "
                              "on this item"}
            answer["waiting"].append(note)
            continue
        read = dict(cursor.get(item["id"]) or {})
        acted, said, clear, relayed, refused = [], [], [], [], []
        changed = False
        for comment in new:
            comment_id = getattr(comment, "comment_id", None)
            if not comment_id:
                continue
            body = getattr(comment, "body", "") or ""
            digest = _hash(body)
            if read.get(str(comment_id)) == digest:
                continue
            if str(comment_id) in spent:
                changed = True
                read[str(comment_id)] = digest
                continue
            author = getattr(comment, "author_id", "") or ""
            acts = owner_lines.acts_in(comment, author_id=owner)
            if not acts:
                if author != owner and owner_lines.acts_in_text(body,
                                                               whole=False):
                    note = {"item": item["id"], "comment_id": str(comment_id),
                            "author": author}
                    answer["relayed"].append(note)
                    relayed.append(note)
                elif author == owner:
                    lines = _lines_for(item)
                    note = {"item": item["id"], "comment_id": str(comment_id),
                            "why": "the comment is not one whole act line",
                            "possible": lines}
                    answer["unclear"].append(note)
                    clear.append(note)
                    told = _tell(governor, item, "Your comment was read and is "
                                 "not one act line. For this item write one of: "
                                 + ", ".join(one + " ..." for one in lines)
                                 + ".", "unclear:" + str(comment_id), at)
                    if told.get("state") == "told":
                        answer["told"].append(told)
                read[str(comment_id)] = digest
                changed = True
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
                    read[str(comment_id)] = digest
                    changed = True
                    continue
                try:
                    done = _apply(governor, act, item, comment, owner, at)
                except Exception as exc:       # noqa: BLE001 - final or transient
                    code = getattr(exc, "code", None) or type(exc).__name__
                    note = {"item": item["id"], "comment_id": str(comment_id),
                            "code": code, "detail": str(exc)[:300]}
                    answer["refused"].append(note)
                    refused.append(note)
                    if code in FINAL:
                        read[str(comment_id)] = digest   # spent for good
                        changed = True
                    continue                # transient: the next tick retries
                done["comment_id"] = str(comment_id)
                answer["acts"].append(done)
                said.append(done)
                acted.append(str(comment_id))
                read[str(comment_id)] = digest
                changed = True
                told = _tell(governor, item, "Recorded: %s, %s. Nothing else "
                             "follows from one comment."
                             % (done.get("done"), done.get("source")),
                             str(comment_id), at)
                if told.get("state") == "told":
                    answer["told"].append(told)
        if changed:
            _record(governor, item, at, {"seen": read, "acted": acted,
                                         "acts": said, "unclear": clear,
                                         "relayed": relayed, "refused": refused})
    return answer
