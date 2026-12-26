"""plan_pause — PLN-5: the tick watches the plan every open run started on.

The rules are `core/plan_watch.py`'s own: the reference is the digest the run
recorded when it started (`plan_watch.run_digest`), a different digest pauses
the run once and names its cause, and only the owner's act ends that pause
(`plan_watch.resume`). This module is the shipped caller the plan row was
missing; it keeps no second rule:

  * **the watch** runs once a tick for every run a governed target's lane holds
    (`ACTIVE` or `PAUSED`), through `plan_watch.watch` and the tracker's own
    `read_plan`. A material answer that records a pause pages the owner once,
    with the exact line the resume takes (`plan_home.owner_line`);
  * **the owner's line** is read from the ticket's own thread: one whole
    `PLAN <KEY> <digest>` line (`plan_home.OWNER_LINE`), written by the account
    the project config names as the tracker's owner
    (`owner_channel.accounts`), and never by a comment the governor wrote
    (`owner_channel._own_comments`). The line is recorded as the owner's ruling
    through the register's one writer (`AuthorityRegister.record_ruling`) with
    the platform's source id, and then handed to `plan_watch.resume`, which
    accepts only the digest the home holds now — so a line for yesterday's plan
    is refused by the module, not here;
  * **a shared account takes nothing** (`owner_channel.channel_state`): when the
    platform says the governor writes as the owner, no comment can be told
    apart and no pause is ended from one.

`paused()` is what the dispatcher asks before it starts or wakes a lane: a run
of the target's ticket whose plan pause is still open is not dispatched to, so
the pause is a stopped lane and not only a ledger row.

**The page is owed while the pause is open.** It is asked for on every tick, not
only the tick that recorded the pause, because a kill or a refused write between
the record and the page would otherwise leave the owner without a word for ever;
the page's condition key keeps it at one.

**The reference is the digest, not the author of the change (R5).** A different
digest in the home is material whoever published it, the harness's own planner
included: the lane would otherwise code a plan nobody publishes any more, and
only the owner's line ends the pause. (`plan_publish.publish` itself writes only
over an empty home or the harness's own text, so over an owner plan the harness
cannot move the digest at all.)
"""
INTERFACE = "PlanPause"


def _tickets(governor):
    """The tracker tickets the governor's targets name, in config order."""
    out = []
    for document in getattr(governor, "targets", ()) or ():
        if not isinstance(document, dict):
            continue
        key = document.get("tracker_ticket")
        if isinstance(key, str) and key and key not in out:
            out.append(key)
    return out


def _runs(conn, tickets):
    """The newest run per ticket that a pause applies to (ACTIVE or PAUSED)."""
    if not tickets:
        return []
    marks = ",".join("?" for _ in tickets)
    rows = conn.execute(
        "SELECT r.id, r.ticket_key, r.state, r.session_id, s.lane FROM runs r "
        "LEFT JOIN sessions s ON s.sid=r.session_id WHERE r.ticket_key IN (%s) "
        "AND r.state IN ('ACTIVE', 'PAUSED') ORDER BY r.rowid DESC" % marks,
        tuple(tickets)).fetchall()
    seen, out = set(), []
    for row in rows:
        if row["ticket_key"] in seen:
            continue
        seen.add(row["ticket_key"])
        out.append({"run": row["id"], "ticket": row["ticket_key"],
                    "state": row["state"], "lane": row["lane"]})
    return out


def paused(governor, target):
    """The open plan pause of this target's newest run, or None (PLN-5).

    Only a pause `plan_watch` made is a pause: a run paused for another cause
    (a budget) carries no plan event and this returns None.
    """
    import plan_watch
    conn = governor.store().connection()
    ticket = str(getattr(target, "tracker_ticket", "") or "")
    if not ticket:
        return None
    row = conn.execute(
        "SELECT id FROM runs WHERE ticket_key=? AND state='PAUSED' "
        "ORDER BY rowid DESC LIMIT 1", (ticket,)).fetchone()
    if row is None:
        return None
    pause = plan_watch.open_pause(conn, row["id"])
    if pause is None:
        return None
    return {"run": row["id"], "pause_id": pause.get("pause_id"),
            "digest_now": pause.get("digest_now"),
            "reasons": list(pause.get("reasons") or ())}


def _page(governor, report, run, pause, at):
    """One page for a pause: the state, and the line the resume takes.

    Called on **every** tick the pause is open, not only the tick that recorded
    it: a kill or a refused write between the record and the page would
    otherwise leave the owner without a word for ever. The page's own condition
    key is the pause's (ticket, run, digest), so a second call is the same page
    and is not posted twice.
    """
    import dispatch
    import plan_home
    reasons = ", ".join(pause.get("reasons") or ("plan_removed",))
    digest = pause.get("digest_now")
    if digest:
        required = plan_home.owner_line(run["ticket"], digest)
        text = ("The plan this run started on has changed (%s); the run is PAUSED "
                "until you accept the plan the home holds now. To end the pause "
                "write one line on this ticket: %s" % (reasons, required))
    else:
        # a removed plan has no line to write: `plan_home.OWNER_LINE` needs a
        # digest, and `plan_watch.resume` refuses a removed plan by design ("a
        # plan must be published before the run goes on"). Telling the owner to
        # write "PLAN <KEY> " would be an instruction that cannot work, so the
        # page asks for the plan and promises the line once it is there.
        text = ("The plan this run started on has been removed (%s); the run is "
                "PAUSED. Publish a plan on this ticket, and this page follows "
                "with the line that ends the pause." % (reasons,))
    return dispatch.page_condition(
        governor, report, "plan_changed",
        [("ticket", run["ticket"]), ("run", run["run"]),
         ("digest", pause.get("digest_now") or "removed")], text, at)


def _owner_line(governor, ticket, accepted):
    """The (comment, line) of the owner's own `PLAN <ticket> <digest>`, or None."""
    import owner_channel
    import plan_home
    if not isinstance(accepted, str) or not accepted:
        return None
    for comment in reversed(owner_channel.owner_comments(governor, ticket)):
        body = getattr(comment, "body", "") or ""
        for match in plan_home.OWNER_LINE.finditer(body):
            if match.group(1) == ticket and match.group(2) == accepted:
                return comment, match.group(0).strip()
    return None


def _record_line(governor, ticket, comment, line):
    """The owner's line as the register's ruling, once per comment."""
    import grant_register
    import interfaces as ifc
    import owner_channel
    source = owner_channel.source_of(governor, comment.comment_id, "tracker")
    register = grant_register.AuthorityRegister(governor.store())
    register.record_ruling(ifc.Ruling(
        ruling_id="plan-line-%s" % str(comment.comment_id), kind="owner_rule",
        text=line, text_hash="", source_id=source, author_kind="owner"))
    return source


def stage(governor, report, at=None):
    """One tick's watch, and the owner's line where a pause is open."""
    import plan_watch
    answer = {"state": "read", "watched": [], "paused": [], "reverted": [],
              "resumed": [], "named": [], "paged": []}
    store = governor.store()
    conn = store.connection()
    for run in _runs(conn, _tickets(governor)):
        try:
            watch = plan_watch.watch(governor.tracker, store, conn, run["run"],
                                     at=at)
        except Exception as exc:               # noqa: BLE001 - one named row
            answer["named"].append({"run": run["run"], "ticket": run["ticket"],
                                    "code": getattr(exc, "code", None)
                                    or type(exc).__name__,
                                    "detail": str(exc)[:300]})
            continue
        answer["watched"].append({"run": run["run"], "status": watch.status,
                                  "digest_now": watch.digest_now})
        if watch.status == plan_watch.MATERIAL and watch.recorded:
            answer["paused"].append(dict(watch.as_dict(), run=run["run"]))
        if watch.status == plan_watch.REVERTED:
            answer["reverted"].append(dict(watch.as_dict(), run=run["run"]))
        pause = plan_watch.open_pause(conn, run["run"])
        if pause is None:
            continue
        paged = _page(governor, report, run, pause, at)
        answer["paged"].append(paged)
        if isinstance(paged, dict) and paged.get("state") in ("refused",
                                                            "not_delivered"):
            answer["named"].append(dict(paged, run=run["run"]))
        if not pause.get("digest_now"):
            continue
        found = _owner_line(governor, run["ticket"], pause["digest_now"])
        if found is None:
            continue
        comment, line = found
        try:
            source = _record_line(governor, run["ticket"], comment, line)
            resumed = plan_watch.resume(store, conn, run["run"], source,
                                        home=governor.tracker, at=at)
        except Exception as exc:               # noqa: BLE001 - one named row
            answer["named"].append({"run": run["run"], "ticket": run["ticket"],
                                    "code": getattr(exc, "code", None)
                                    or type(exc).__name__,
                                    "detail": str(exc)[:300]})
            continue
        answer["resumed"].append(dict(resumed.as_dict(), run=run["run"],
                                      source=source))
    return answer
