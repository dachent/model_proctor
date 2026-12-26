#!/usr/bin/env python3
"""incident_close — the owner's recorded answer closes an incident (STO-4, AUT-8).

An open incident keeps its lane blocked: the governor starts nothing there, the
gate refuses the lane's writes, and the planner names `planner_blocked`. The only
way out is the owner's own recorded answer, and this module is where the tick
reads it.

The route is now the owner channel's (`gov/owner_channel.py`): this module is the
close itself, and `close_one` is what one `CLOSE <incident id>` act calls.

The route, in the order the checks run:

  1. **where.** The page for the incident is written to the configured
     `page_ticket`; the answer is read from that same ticket's comment list, so a
     comment on another ticket is not an answer to this page.
  2. **whose.** The comment's author is compared with the project's `code.owner`
     — an account id, never a display name. A lane, an agent, or a stranger is
     not the owner, and their comment carries no act (`owner_lines.acts_in`).
  3. **what.** The whole comment is one act line, `CLOSE <incident id>`, read by
     the one parser (`owner_lines`); prose, a quoted line, a fenced one and an
     act among other words are all text.
  4. **which.** The act names the incident it closes. An answer that names
     another incident closes nothing here.
  5. **once.** A comment closes at most one incident: its id is recorded in the
     store (`incident_close` events) and never used again, so an edited or
     re-quoted answer cannot close a second one.

The close itself is `core/incidents.py`'s own (`incidents.close`), with the
comment's flattened body as the record and its comment id as the source id — the
two things that close demands. Under one Windows login the actor cannot be
proven, so the record says **stated, not proven** and the close is one event the
owner can read back.

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(_HERE)):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import interfaces as ifc  # noqa: E402
import incidents_store  # noqa: E402
import owner_lines  # noqa: E402
import tracker_text  # noqa: E402

INTERFACE = "IncidentClose"
ACT = "CLOSE"
EVENT = "incident_close"
STATED = "stated, not proven, under one login"


def _wiring():
    import wiring
    return wiring


def owner_of(governor):
    """The account the project names as its owner, or "" when it names none."""
    try:
        project = _wiring().project_of(governor)
    except Exception:                        # noqa: BLE001 - no project, no owner
        return ""
    config = getattr(project, "config", None) or {}
    # a validated config's mappings are read-only views, not dicts
    code = config.get("code") if isinstance(config, Mapping) else None
    owner = code.get("owner") if isinstance(code, Mapping) else None
    return owner.strip() if isinstance(owner, str) else ""


def _spent(governor):
    """The comment ids already used as a close, from the store's own events."""
    conn = governor.store().connection()
    used = set()
    for row in conn.execute("SELECT payload FROM events WHERE entity_type=?",
                            (EVENT,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("comment_id"):
            used.add(str(body["comment_id"]))
    return used


def close_one(governor, incident_id, comment, owner, at):
    """One close in the store's own transaction, and one event for the comment.

    The close is `incidents_store.close_incident`, the same conditional update the
    gate's store uses: one close wins, a second reads "already closed". The
    record is the comment's flattened body (it names the incident, which the act
    line carries) and the source id its comment id, so the store keeps a close
    nobody can repeat. `incidents.close` is not used: it resolves the store as
    `<state>/control.db`, and the governor's store is the file it was configured
    with — one store, whichever path it is reached by.
    """
    body = tracker_text.flatten(getattr(comment, "body", "") or "")
    store = governor.store()
    conn = store.connection()
    with store.unit(conn):
        row = incidents_store.close_incident(conn, incident_id, body,
                                             str(comment.comment_id), at=at)
        payload = {"incident": incident_id,
                   "comment_id": str(comment.comment_id), "author": owner,
                   "proof": STATED, "state": "closed"}
        store.append(conn, ifc.Event(
            event_id="incident_close:%s:%s" % (incident_id, comment.comment_id),
            kind="incident", entity_type=EVENT, entity_id=str(incident_id),
            at=at, payload=payload), 0)
    return {"incident": incident_id, "comment_id": str(comment.comment_id),
            "state": "closed", "author": owner, "proof": STATED,
            "row": (row if isinstance(row, dict) else None)}


def take(governor, *, at=None):
    """Read the page ticket's answers; close the incidents the owner named."""
    at = at or governor.now()
    ticket = governor.config.get("page_ticket")
    state = governor.config.get("state")
    owner = owner_of(governor)
    answer = {"state": "read", "open": 0, "closed": [], "refused": [],
              "why": None}
    if not ticket:
        answer.update(state="not_configured",
                      why="no page_ticket: the answer is read where the page "
                          "was written")
        return answer
    if not owner:
        answer.update(state="not_configured",
                      why="no code.owner: without it a lane or an agent could "
                          "write the close")
        return answer
    if not state:
        answer.update(state="not_configured",
                      why="no state root: the incident store is not named")
        return answer
    try:
        rows = incidents_store.open_incidents(governor.store().connection())
    except Exception as exc:                 # noqa: BLE001 - unreadable, named
        answer.update(state="unreadable",
                      why="%s: %s" % (type(exc).__name__, str(exc)[:200]))
        return answer
    rows = [row for row in rows or () if isinstance(row, dict) and row.get("id")]
    answer["open"] = len(rows)
    if not rows:
        return answer
    open_ids = [str(row["id"]) for row in rows]
    spent = _spent(governor)
    try:
        comments = list(governor.tracker.read_comments(ticket) or ())
    except ifc.InterfaceRefused as exc:
        answer.update(state="unreadable", why=exc.detail or exc.code)
        return answer
    chosen = {}
    for comment in comments:
        comment_id = getattr(comment, "comment_id", None)
        if not comment_id or str(comment_id) in spent:
            continue
        for act in owner_lines.acts_in(comment, author_id=owner):
            if act.kind == ACT and act.ticket in open_ids:
                chosen[act.ticket] = comment
    for incident_id in open_ids:
        comment = chosen.get(incident_id)
        if comment is None:
            continue
        try:
            answer["closed"].append(close_one(governor, incident_id, comment,
                                               owner, at))
        except Exception as exc:             # noqa: BLE001 - one named refusal
            answer["refused"].append(
                {"incident": incident_id,
                 "code": getattr(exc, "code", None) or type(exc).__name__,
                 "detail": str(exc)[:300]})
    return answer
