"""owner_asks — the owner's questions the governor itself produces (AUT-5, AUT-7).

The Done question is `gov/dispatch.ask_done`'s; until train 8 it was the only one
the product built, so the step, setting and definitional-ruling questions were
proven only on questions a test wrote. This module is the producer, and every
fact in it comes from a store the tick already read:

  * **a step** (AUT-5): a governed ticket the ledger holds no current plan for
    asks the owner for the step the project config names as the owner's
    (`owner_only_steps`). The filter decides: a step the agent's own tools hold is
    `ask_agent_can_do` and is not shown, a signature on a step that is not the
    owner's is `ask_signature_not_authority`, and either refusal is a named row —
    a refused question is never in the message;
  * **a setting** (AUT-5, R12/R23): the CFG-2 verdict refuses a mandatory
    setting. For the harness's own project the ask names that one setting, the
    value the config states and the one the plan requires; for another project
    the filter refuses it (`ask_foreign_setting_missing`) — dispatch is refused
    and the owner is not asked to change a project's setting;
  * **a ruling** (AUT-7): a definitional ruling in the register that is not
    decided asks the owner to pick one of its candidates. The filter measures the
    ruling first (`definitional.Definitional.measure`, run by the governor as an
    ordinary worker process against the sprint branch) and refuses a measurement
    that gives one result for every candidate (`ask_measurement_not_discriminating`).

Every kept question goes through `filter_ask` — the module keeps no second
template, no second filter and no second record — and the message is delivered
once by the governor's own `pages.page`, under the key of its parts. A question
whose page is already posted, with the facts it was written from unchanged,
costs nothing on a later tick: the key is the same, so it is not filtered again
and nothing is measured or recorded.

**Who reads the answer.** The ruling question's page carries one exact line per
candidate — `RULING <id> <candidate>`, as the plan pause's page carries its PLAN
line — so the owner can write the answer back. The line is read on the ticket,
only from the lines `owner_lines._outside` lets an act stand on (a quoted,
fenced, listed, struck or escaped line is text) and only when the whole comment
is that act, with `owner_channel.owner_comments` and applied by the register's
one writer
(`definitional.Definitional.decide_definitional`, which re-checks the owner's
source and the ruling's stored measurement) — without it the question would stand
for ever. The setting and step questions need no reader of their own: the next
tick reads the setting again and the plan appears on the ticket, and each is
re-asked only when its own facts move.
"""

INTERFACE = "OwnerAsks"
KINDS = ("step", "setting", "ruling")
MANDATE_PLAN = "publish the plan"
#: The owner's answer to a ruling question: `RULING <ruling id> <candidate>`, one
#: whole line. The lines that may carry it are `owner_lines._outside`'s — the same
#: helper the owner's acts go through, so a quoted, fenced, listed, struck or
#: escaped line is text and not an act.
RULING_LINE = __import__("re").compile(
    r"^RULING[ \t]+(?P<id>[A-Za-z0-9][A-Za-z0-9._-]*)[ \t]+"
    r"(?P<candidate>[^\s]+)$")


def _stores(governor, config, repo, integration_ref, at=None):
    """The ask's stores, from the governor's own ledger and the project config."""
    import ask as ask_module
    register = governor.register()
    stores = ask_module.stores_for(governor.store(), register=register,
                                   config=config, at=at)
    if repo:
        # AUT-7's measurement is an ordinary worker process under the governor's
        # own lease store, against the sprint branch the lane is cut from
        stores["measurement"] = {"repo": str(repo),
                                 "integration_ref": integration_ref,
                                 "leases": governor.leases()}
    else:
        stores["measurement"] = {}
    return stores


def _project(governor):
    """(the project's config, its id, the checkout, the base the lane is cut from)."""
    import wiring
    wired = wiring.project_of(governor)
    config = dict(getattr(wired, "config", None) or {}) if wired is not None else {}
    project = str(config.get("project_id") or "")
    checkout = governor.config.get("repo_checkout")
    return config, project, checkout


def _targets(governor):
    import targets as targets_module
    out = []
    for index, document in enumerate(getattr(governor, "targets", ()) or ()):
        try:
            out.append(targets_module.read(document, call="owner_asks[%d]" % index))
        except Exception:                      # noqa: BLE001 - a refused target
            continue                           # its own refusal is dispatch's row
    return out


def _current_plan(governor, ticket):
    import plan_home
    conn = governor.store().connection()
    try:
        if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                        (ticket,)).fetchone() is None:
            return None
        return plan_home.current(conn, ticket)
    except Exception:                          # noqa: BLE001 - not a plan, no ask
        return None


def _step_asks(governor, at=None):
    """A ticket with no plan asks the owner for the step the config makes theirs.

    Only a project config that names the step (`owner_only_steps` or
    `agent_tools`) is asked about: with neither, the step's ownership is unknown,
    and an ask about a step nobody has said is the owner's is the noise R8
    refuses.
    """
    config, _project_id, _checkout = _project(governor)
    named = set(config.get("owner_only_steps") or ())         | set(config.get("agent_tools") or ())
    if not (named & {MANDATE_PLAN, "publish_plan"}):
        return []
    out = []
    for target in _targets(governor):
        if _current_plan(governor, target.tracker_ticket) is not None:
            continue
        out.append({"kind": "question", "ticket": target.tracker_ticket,
                    "questions": [{
            "id": "step:publish-plan:%s" % target.tracker_ticket,
            "kind": "step", "subject": target.tracker_ticket,
            "text": "The lane %s has no plan on %s; the plan is yours to "
                    "publish." % (target.lane, target.tracker_ticket),
            "options": ["yes", "no"],
            "step": {"what": MANDATE_PLAN, "tool": "publish_plan"}}]})
    return out


def _setting_asks(governor, at=None):
    """The CFG-2 refusal of a mandatory setting, as one question about it."""
    import wiring
    verdict = wiring.settings_verdict(governor, at)
    if not isinstance(verdict, dict) or verdict.get("state") == "ok":
        return []
    name = verdict.get("setting")
    if not isinstance(name, str) or not name:
        return []
    _config, project, _checkout = _project(governor)
    reason = str(verdict.get("reason") or verdict.get("state") or "refused")
    return [{"kind": "question", "questions": [{
        "id": "setting:%s:%s" % (name, project or "harness"),
        "kind": "setting", "subject": name,
        "text": "The setting %s reads %s on %s; the project's dispatch is "
                "refused until it reads present." % (
                    name, reason, verdict.get("ref") or "the project"),
        "options": ["yes", "no"],
        "setting": {"name": name, "new": "present",
                    "why": "CFG-2: a mandatory setting that is not present "
                           "refuses dispatch"}}]}]


def _undecided_rulings(governor):
    """The definitional rulings recorded and not decided, oldest first."""
    conn = governor.store().connection()
    try:
        rows = conn.execute(
            "SELECT id, question FROM definitional_rulings "
            "WHERE condition_state='OPEN' ORDER BY rowid").fetchall()
    except Exception:                          # noqa: BLE001 - no table, no ask
        return []
    out = []
    for row in rows:
        decided = conn.execute(
            "SELECT 1 FROM events WHERE entity_type='definitional' AND "
            "entity_id=? AND json_extract(payload, '$.cause')='decided'",
            (row["id"],)).fetchone()
        if decided is None:
            out.append((row["id"], row["question"]))
    return out


DECIDED = "ruling_decided"


def _decide_rulings(governor, at=None):
    """The owner's own `RULING <id> <candidate>` line decides the ruling.

    A ruling question with no reader stands for ever, so the answer is read here
    and applied by the register's own writer
    (`definitional.Definitional.decide_definitional`, which also re-checks the
    owner's source and the ruling's stored measurement). The line is read on the
    ticket the questions are written on, with `owner_channel.owner_comments` —
    the same guard the plan pause uses — and a candidate the ruling does not
    name is not an answer. The setting and step questions need no reader: the
    next tick reads the setting again, and the plan appears on the ticket.
    """
    import definitional
    import owner_channel
    import owner_lines
    answer = []
    ticket = str(governor.config.get("page_ticket") or "")
    undecided = dict(_undecided_rulings(governor))
    if not ticket or not undecided:
        return answer
    reader = definitional.Definitional(governor.register())
    for comment in reversed(owner_channel.owner_comments(governor, ticket)):
        body = getattr(comment, "body", "") or ""
        # as `owner_lines.acts_in` reads its acts: the lines that may carry an
        # act are `_outside`'s (a quoted, listed, fenced, struck or escaped line
        # is text), and a comment holding one line that is not the act carries
        # none at all
        lines = [line for line in owner_lines._outside(body) if line.strip()]
        matches = [RULING_LINE.match(line.strip()) for line in lines]
        if not matches or any(one is None for one in matches):
            continue
        for match in matches:
            ruling_id, candidate = match.group(1), match.group(2)
            if ruling_id not in undecided:
                continue
            try:
                source = owner_channel.source_of(governor, comment.comment_id,
                                                 "tracker")
                closed = reader.decide_definitional(ruling_id, candidate,
                                                    source)
            except Exception as exc:           # noqa: BLE001 - one named row
                answer.append({"ruling": ruling_id, "candidate": candidate,
                               "state": "refused",
                               "code": getattr(exc, "code", None)
                               or type(exc).__name__,
                               "detail": str(exc)[:300]})
                continue
            undecided.pop(ruling_id, None)
            answer.append({"ruling": ruling_id, "candidate": candidate,
                           "state": DECIDED, "source": source,
                           "chosen": getattr(closed, "chosen_candidate", None)})
    return answer


def _ruling_asks(governor, at=None):
    """An undecided definitional ruling: the owner picks one of its candidates."""
    import definitional

    out = []
    reader = definitional.Definitional(governor.register())
    for ruling_id, question in _undecided_rulings(governor):
        ruling = reader._ruling(governor.store().connection(), ruling_id)
        candidates = tuple(getattr(ruling, "candidates", ()) or ())
        options = list(candidates) or ["yes", "no"]
        lines = ["RULING %s %s" % (ruling_id, candidate)
                 for candidate in options]
        out.append({"kind": "question", "lines": lines,
                    "questions": [{
            "id": "ruling:%s" % ruling_id, "kind": "decision",
            "subject": ruling_id,
            "text": "Which reading settles this: %s?" % (question or ruling_id),
            "options": options,
            "ruling": {"id": ruling_id}}]})
    return out


def _key(question):
    """The page key of one question: its kind, subject and text, and nothing else."""
    import pages
    return pages.key_for("owner_ask", pages.digest_of(
        [("kind", question.get("kind") or ""),
         ("subject", str(question.get("subject") or question.get("id") or "")),
         ("text", question.get("text") or "")]))


def ask_now(governor, at=None):
    """Every question this tick can put to the owner, filtered and delivered.

    A question already delivered, with the facts it was written from unchanged,
    costs nothing: its page key is posted, so it is not filtered again (no
    measurement process, no ledger row). A tick that ends a ruling by the
    owner's answer (`_decide_rulings`) runs first, so the question it answered
    is not produced again.
    """
    import ask as ask_module
    import pages
    answer = {"state": "read", "asked": [], "refused": [], "nothing": [],
              "paged": [], "settled": [], "decided": []}
    config, _project_id, checkout = _project(governor)
    base = ""
    for document in getattr(governor, "targets", ()) or ():
        if isinstance(document, dict) and document.get("base_ref"):
            base = str(document.get("base_ref"))
            break
    stores = _stores(governor, config, checkout, base, at=at)
    try:
        answer["decided"] = _decide_rulings(governor, at)
    except Exception as exc:                   # noqa: BLE001 - one named row
        answer["refused"].append({"family": "decide",
                                  "code": getattr(exc, "code", None)
                                  or type(exc).__name__,
                                  "detail": str(exc)[:300]})
    conn = governor.store().connection()
    built = []
    for family, produce in (("step", _step_asks), ("setting", _setting_asks),
                            ("ruling", _ruling_asks)):
        try:
            built.extend(produce(governor, at))
        except Exception as exc:               # noqa: BLE001 - one named row
            answer["refused"].append({"family": family,
                                      "code": getattr(exc, "code", None)
                                      or type(exc).__name__,
                                      "detail": str(exc)[:300]})
    for ask in built:
        question = ask["questions"][0]
        key = _key(question)
        if pages.posted(conn, key):
            answer["settled"].append(question["id"])
            continue
        try:
            filtered = ask_module.filter_ask(ask, stores)
        except Exception as exc:               # noqa: BLE001 - one named row
            answer["refused"].append({"ask": ask.get("questions", [{}])[0].get("id"),
                                      "code": getattr(exc, "code", None)
                                      or type(exc).__name__,
                                      "detail": str(exc)[:300]})
            continue
        for one in filtered.get("refused") or ():
            answer["refused"].append(dict(one, ask="refused"))
        if filtered.get("nothing") or not filtered.get("rendered"):
            answer["nothing"].append(ask["questions"][0]["id"])
            continue
        delivered = _deliver(governor, ask, filtered, key, at)
        row = {"id": question["id"],
               "kind": question.get("kind"),
               "recorded": list(filtered.get("recorded") or ()),
               "routed": list(filtered.get("routed") or ())}
        row.update(delivered)
        answer["asked"].append(row)
        if delivered.get("state") == "delivered":
            answer["paged"].append(delivered.get("key"))
    return answer


def _deliver(governor, ask, filtered, key, at=None):
    """One message for the owner, once, by the governor's own page writer."""
    import pages
    question = ask["questions"][0]
    # the ticket the question is written on is the producer's own answer or the
    # governor's page ticket -- never a subject that merely looks like a key
    ticket = str(ask.get("ticket") or governor.config.get("page_ticket") or "")
    if not ticket:
        return {"state": "not_delivered",
                "why": "no ticket to write the question on"}
    text = filtered.get("rendered") or ""
    lines = [str(one) for one in (ask.get("lines") or ()) if str(one).strip()]
    if lines:
        # the page holds the exact line(s) the owner writes back, as the plan
        # pause's page does: a question nobody can answer is not a question
        text = "%s\n\nTo answer write one line on this ticket:\n%s" % (
            text, "\n".join(lines))
    try:
        written = pages.page(governor.store(), governor.store().connection(),
                             governor.writer(), governor.tracker, ticket=ticket,
                             key=key, code="owner_ask", text=text,
                             at=at, state_root=governor.state)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        return {"state": "refused", "key": key,
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "detail": str(exc)[:300]}
    return {"state": "delivered", "key": key, "ticket": ticket,
            "comment_id": getattr(written, "comment_id", None)}
