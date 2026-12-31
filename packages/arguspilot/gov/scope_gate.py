#!/usr/bin/env python3
"""scope_gate — the owner's ruling, its directives, its Go and its scope text, at a start.

AUT-3 and AUT-4 name four refusals at dispatch. This module is the one caller
`closure_scope`'s dispatch rules have in the governor, and
`gov/dispatch._one_target` calls it once, after the readiness verdict and before
anything is leased:

  * **an unwritten directive** — an owner directive of the ticket with no
    write-back row: `directive_unwritten` (AUT-3, 5.1 #33);
  * **an untracked "Go"** — the ticket's own text carries a GO the register does
    not back: `go_untracked` (AUT-3, 5.1 #53);
  * **the owner's hold** — a "do not start <key>" line on the ticket: `go_held`;
  * **a scope text changed after its approval** — `docs/g0/scopes/<id>.md` at the
    target's own base ref no longer hashes to the G0 pin's digest:
    `scope_changed` (AUT-2's "a scope changed after the G0 manifest is not
    approved").

The first three are the **ticket's** rules and need no scope ruling: they run for
every ticket, because the normal ticket is one the owner ruled no scope about.
Only the ruling's own checks (`scope_ruling_missing`, `scope_order_unknown`,
`scope_withdrawn`, a register that will not read) depend on a ruling, and a ticket
without one is *unruled*, not refused.

**The scope text is read where the item stands.** The pin names one repository and
one commit; reading the documents at that commit would compare a text with itself
and could never see a change. So the documents are read at the **target's base
ref** — the text the item would stand on now — and `register.scope_approved`
compares that text with the digest the pin approved. A target of another
repository is not judged by this pin: its documents are not there, and a pin
states nothing about them. The twelve reads happen once per base per tick (the
tick's own `cache`), not once per target.

**What this gate cannot read it does not judge.** The item's change set has no
reader before a start — the ticket, the plan body, the target and the governor's
configuration carry no paths, and the frozen `CodeHost` states no diff (its
`compare` gives ahead/behind only) — so the outside-the-scope direction is not
answered here. It belongs to the merge bar, which holds the PR's `changed_paths`
and calls `closure_scope.dispatch_verdict` with them.

Stdlib only, Python 3.10.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_PKG))
for _path in (os.path.join(_REPO, "core"), _PKG, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "ScopeGate"
#: This module is a seam, not a control of its own: the codes it raises are
#: `closure_scope`'s (their live rows name that module), so it claims none (CTL-1).
CONTROLS = ()
#: The scope documents the G0 pin approves, by the pin's own ids.
SCOPE_PATH = "docs/g0/scopes/%s.md"
SCOPE_CHANGED = "scope_changed"
SCOPE_UNREAD = "scope_unread"


class GateRefused(RuntimeError):
    """A scope question the gate could not have answered, named."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail or ""
        super().__init__("%s refused (%s): %s" % (call, code, self.detail))


def _text_of(governor, ticket):
    """The ticket's own text — its title and body, the words the owner wrote."""
    try:
        view = governor.tracker.read_ticket(ticket)
    except Exception as exc:                   # noqa: BLE001 - one refusal
        raise GateRefused(
            "ticket", getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
            "the ticket's text cannot be read, so its Go lines cannot be "
            "judged (%s)" % (getattr(exc, "detail", None) or exc,)) from None
    if view is None:
        raise GateRefused("ticket", ifc.KEY_LOOKUP_MISSING,
                          "the tracker states no ticket %r" % (ticket,))
    return "%s\n%s" % (getattr(view, "title", None) or "",
                       getattr(view, "body", None) or "")


def _pinned(register):
    """(pin, why): the G0 pin, or None when the store holds none.

    "No pin" and "a pin that will not read" are told apart on the register's own
    table, because the register's `pin()` refuses both with one code: a store
    with no import has approved no scope text, while an import that cannot be
    read has approved one the gate cannot check.
    """
    try:
        row = register.connection().execute(
            "SELECT 1 FROM g0_manifest LIMIT 1").fetchone()
    except Exception as exc:                   # noqa: BLE001 - unreadable
        raise GateRefused("pin", ifc.SCHEMA_REFUSED,
                          "the manifest table cannot be read: %s"
                          % type(exc).__name__) from None
    if row is None:
        return None
    try:
        return register.pin()
    except Exception as exc:                   # noqa: BLE001 - named
        raise GateRefused("pin", getattr(exc, "code", None)
                          or ifc.SCHEMA_REFUSED,
                          "the G0 pin cannot be read: %s"
                          % (getattr(exc, "detail", None) or exc)) from None


def _documents(host, ref, scope_ids, cache):
    """{scope id: (text, why)} at one ref, read once per base per tick."""
    key = ("scope_docs", ref)
    if isinstance(cache, dict):
        held = cache.get(key)
        if isinstance(held, dict):
            return held
    out = {}
    for scope_id in scope_ids:
        path = SCOPE_PATH % (scope_id,)
        try:
            text = host.read_blob(ref, path)
        except Exception as exc:               # noqa: BLE001 - unknown
            out[scope_id] = (None, "%s at %r cannot be read (%s): an unread "
                                    "scope text is not the approved one"
                             % (path, ref, getattr(exc, "code", None) or exc))
            continue
        if not text:
            out[scope_id] = (None, "%s at %r is empty" % (path, ref))
            continue
        out[scope_id] = (text, "")
    if isinstance(cache, dict):
        cache[key] = out
    return out


def scope_drift(governor, target, register, cache=None):
    """(code, subject, detail) for the first scope document that moved, or None.

    Only the pin's own repository is judged: the pin states nothing about another
    repository's documents. The text is the target's base ref **now**, and the
    comparison is the pin's digest, through `scope_approved`.
    """
    pin = _pinned(register)
    if pin is None:
        return None
    scopes = pin.get("scopes") or {}
    if not isinstance(scopes, dict) or not scopes:
        return None
    if str(getattr(target, "repo", "") or "") != str(pin.get("repo") or ""):
        return None
    ref = str(getattr(target, "base_ref", "") or "")
    host = governor.code_host
    if host is None or not ref:
        return (SCOPE_UNREAD, "base",
                "the target states no base ref to read the scope documents at, "
                "or the governor has no code host")
    documents = _documents(host, ref, sorted(scopes), cache)
    for scope_id in sorted(scopes):
        text, why = documents.get(scope_id, (None, "no read"))
        if text is None:
            return (SCOPE_UNREAD, scope_id, why)
        try:
            approved = register.scope_approved(scope_id, text)
        except Exception as exc:               # noqa: BLE001 - named
            raise GateRefused(
                "scope_approved", getattr(exc, "code", None)
                or ifc.SCHEMA_REFUSED,
                "%s cannot be judged: %s"
                % (scope_id, getattr(exc, "detail", None) or exc)) from None
        if not approved:
            return (SCOPE_CHANGED, scope_id,
                    "%s at %r is not the text the G0 manifest approved for %r: "
                    "the scope changed after its approval, so no item under it "
                    "starts until the owner re-approves"
                    % (SCOPE_PATH % scope_id, ref, scope_id))
    return None


def _refused(target, code, detail, subject):
    return {"target": target.key, "state": "refused", "lane": target.lane,
            "code": code, "subject": subject,
            "detail": "the scope gate refused it: %s" % (detail,)}


def check(governor, target, *, report=None, at=None, cache=None):
    """None when the item may start; the refusal dict (paged once) otherwise."""
    import closure_scope
    ticket = target.tracker_ticket
    register = governor.register()
    # AUT-3#1 (I-2/I-3): a ticket whose owner words could not be read this tick
    # is held by name -- "not read" is never "no directives", and a crash in
    # the stage is that ticket's hold, not a silent start
    unread = _unread_hold(report, ticket)
    if unread is not None:
        return _page(governor, target, unread.get("code") or ifc.ADAPTER_UNKNOWN,
                     ticket,
                     unread.get("detail")
                     or "the owner's comments could not be read (AUT-3#1)",
                     report, at)
    text = _text_of(governor, ticket)
    # AUT-3: the write-back, the owner's hold and the Go are the ticket's own
    # rules and run for every ticket -- the ticket the owner ruled no scope
    # about is the normal one
    try:
        closure_scope.dispatch_rules(register, ticket, ticket_text=text)
    except closure_scope.ScopeRefused as exc:
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        return _page(governor, target, code, ticket,
                     getattr(exc, "detail", None) or str(exc), report, at)
    # AUT-4: the ruling's own checks, for the tickets that have one
    try:
        closure_scope.newest_scope_ruling(register, ticket)
    except closure_scope.ScopeRefused as exc:
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        if code != closure_scope.SCOPE_RULING_MISSING:
            return _page(governor, target, code, ticket,
                         getattr(exc, "detail", None) or str(exc), report, at)
    except Exception as exc:                   # noqa: BLE001 - one refusal
        raise GateRefused("ruling", getattr(exc, "code", None)
                          or ifc.SCHEMA_REFUSED,
                          "the scope rulings cannot be read: %s"
                          % (getattr(exc, "detail", None) or exc)) from None
    # AUT-2 R23: the ruling this ticket depends on, disputed by two relays that
    # pass the owner's words on differently, holds the work that depends on it --
    # one page per (target, ruling); "resolved" lifts it on the next tick
    try:
        disputed = closure_scope.disputed_ruling(register, ticket)
    except closure_scope.ScopeRefused as exc:
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        return _page(governor, target, code, ticket,
                     getattr(exc, "detail", None) or str(exc), report, at)
    except Exception as exc:                   # noqa: BLE001 - held, not free
        raise GateRefused("ruling", getattr(exc, "code", None)
                          or ifc.SCHEMA_REFUSED,
                          "the relay conflicts cannot be read: %s"
                          % (getattr(exc, "detail", None) or exc)) from None
    if disputed is not None:
        ruling, relay_a, relay_b = disputed
        return _page(governor, target, "relay_conflict", ruling,
                     "ruling %s is passed on by two relays with different words "
                     "(%s and %s); the work that depends on it is held until the "
                     "owner resolves them" % (ruling, relay_a, relay_b),
                     report, at, ticket=ticket)
    # AUT-2: the scope text the pin approved, read where this target stands
    drift = scope_drift(governor, target, register, cache=cache)
    if drift is not None:
        code, subject, detail = drift
        return _page(governor, target, code, subject, detail, report, at,
                     ticket=ticket)
    return None


def _unread_hold(report, ticket):
    """This ticket's own unread hold from the tick's directive stage, or None.

    A hold that names no ticket (the stage could not start at all) is every
    ticket's hold for this tick. Only the read/record holds (`kind` "unread")
    refuse here: a hold on the write-back leaves the directive unwritten, and the
    register's own rule (`directive_unwritten`) is what names that.
    """
    answer = getattr(report, "directive_writeback", None)
    if not isinstance(answer, dict):
        return None
    for one in answer.get("held") or ():
        if not isinstance(one, dict) or one.get("kind") != "unread":
            continue
        held_ticket = str(one.get("ticket") or "")
        if not held_ticket or held_ticket == str(ticket):
            return one
    return None


def _page(governor, target, code, subject, detail, report, at, ticket=None):
    """One refusal, one page: the condition is (code, target, ticket)."""
    import dispatch
    text = ("%s: %s does not start. %s"
            % (code, target.key, detail))
    dispatch.page_condition(
        governor, report, code,
        [("target", target.key), ("ticket", str(ticket or target.tracker_ticket)),
         ("subject", str(subject))], text, at)
    return _refused(target, code, detail, str(subject))
