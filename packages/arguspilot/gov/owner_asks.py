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
once by the governor's own `pages.page`, under the key of its parts.
"""
import hashlib

INTERFACE = "OwnerAsks"
KINDS = ("step", "setting", "ruling")
MANDATE_PLAN = "publish the plan"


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


def _ruling_asks(governor, at=None):
    """An undecided definitional ruling: the owner picks one of its candidates."""
    import definitional

    out = []
    reader = definitional.Definitional(governor.register())
    for ruling_id, question in _undecided_rulings(governor):
        ruling = reader._ruling(governor.store().connection(), ruling_id)
        candidates = tuple(getattr(ruling, "candidates", ()) or ())
        out.append({"kind": "question", "questions": [{
            "id": "ruling:%s" % ruling_id, "kind": "decision",
            "subject": ruling_id,
            "text": "Which reading settles this: %s?" % (question or ruling_id),
            "options": list(candidates) or ["yes", "no"],
            "ruling": {"id": ruling_id}}]})
    return out


def ask_now(governor, at=None):
    """Every question this tick can put to the owner, filtered and delivered."""
    import ask as ask_module
    import pages
    answer = {"state": "read", "asked": [], "refused": [], "nothing": [],
              "paged": []}
    config, _project_id, checkout = _project(governor)
    base = ""
    for document in getattr(governor, "targets", ()) or ():
        if isinstance(document, dict) and document.get("base_ref"):
            base = str(document.get("base_ref"))
            break
    stores = _stores(governor, config, checkout, base, at=at)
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
        delivered = _deliver(governor, ask, filtered, at)
        row = {"id": ask["questions"][0]["id"],
               "kind": ask["questions"][0].get("kind"),
               "recorded": list(filtered.get("recorded") or ()),
               "routed": list(filtered.get("routed") or ())}
        row.update(delivered)
        answer["asked"].append(row)
        if delivered.get("state") == "delivered":
            answer["paged"].append(delivered.get("key"))
    return answer


def _deliver(governor, ask, filtered, at=None):
    """One message for the owner, once, by the governor's own page writer."""
    import pages
    question = ask["questions"][0]
    subject = str(question.get("subject") or question.get("id") or "")
    # the ticket the question is written on is the producer's own answer or the
    # governor's page ticket -- never a subject that merely looks like a key
    ticket = str(ask.get("ticket") or governor.config.get("page_ticket") or "")
    if not ticket:
        return {"state": "not_delivered",
                "why": "no ticket to write the question on"}
    try:
        key = pages.key_for("owner_ask", pages.digest_of(
            [("kind", question.get("kind") or ""), ("subject", subject),
             ("text", question.get("text") or "")]))
    except Exception as exc:                   # noqa: BLE001 - no key, no page
        return {"state": "refused", "code": getattr(exc, "code", None)
                or type(exc).__name__}
    try:
        written = pages.page(governor.store(), governor.store().connection(),
                             governor.writer(), governor.tracker, ticket=ticket,
                             key=key, code="owner_ask",
                             text=filtered.get("rendered") or "",
                             at=at, state_root=governor.state)
    except Exception as exc:                   # noqa: BLE001 - one named refusal
        return {"state": "refused", "key": key,
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "detail": str(exc)[:300]}
    return {"state": "delivered", "key": key, "ticket": ticket,
            "comment_id": getattr(written, "comment_id", None)}
