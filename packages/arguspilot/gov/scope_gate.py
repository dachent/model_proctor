#!/usr/bin/env python3
"""scope_gate — the owner's ruled scope, its directives and its Go, before a start.

AUT-3 and AUT-4 name four refusals at dispatch. This module is the one caller
`closure_scope.dispatch_verdict` and `AuthorityRegister.scope_approved` have in
the governor, and `gov/dispatch._one_target` calls it once, after the readiness
verdict and before anything is leased:

  * **a directive not written back** — an owner directive of the ticket with no
    write-back row: `directive_unwritten` (AUT-3, 5.1 #33);
  * **an untracked "Go"** — the ticket's own text carries a GO the register does
    not back: `go_untracked` (AUT-3, 5.1 #53);
  * **the owner's hold** — a "do not start" line on the ticket: `go_held`;
  * **a scope text changed after its approval** — `docs/g0/scopes/<id>.md` at the
    pinned ref no longer hashes to the G0 pin's digest for that id:
    `scope_changed` (AUT-2's "a scope changed after the G0 manifest is not
    approved"). A scope document the ref does not carry, or a pin that will not
    read, is `scope_unread` — unknown, so the item does not start.

The gate judges the owner's own ruling and nothing else. A ticket with no owner
scope ruling is *unruled*, not refused: there is no approved scope to judge the
item against, and the other gates stand (the plan, the settings, the readiness).
Without a G0 pin the scope-text rule is inert for the same reason: nothing was
approved, so no text can have moved.

**What this gate cannot read it does not judge.** The item's change set has no
reader before a start — the ticket, the plan, the target and the governor's
configuration carry no paths, and the frozen `CodeHost` has no diff (its
`compare` states ahead/behind only) — so `dispatch_verdict` is asked with an empty
change list and the outside-the-scope direction is not answered here. It is
answered where a change set exists: `closure_scope`'s own CLI and the replay.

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
RULING_UNREAD = "scope_ruling_unread"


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


def _pinned(governor, register):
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


def scope_drift(governor, register):
    """(code, subject, detail) for the first scope document that moved, or None.

    Every scope the pin lists is read at the pinned ref through the governor's
    own code host, and `scope_approved` decides: the pin's digest, not this
    module's opinion of the text.
    """
    pin = _pinned(governor, register)
    if pin is None:
        return None
    scopes = pin.get("scopes") or {}
    if not isinstance(scopes, dict) or not scopes:
        return None
    host = governor.code_host
    ref = pin.get("ref") or ""
    if host is None or not isinstance(ref, str) or not ref:
        return (SCOPE_UNREAD, "g0",
                "the pin names no ref to read the scope documents at, or the "
                "governor has no code host")
    for scope_id in sorted(scopes):
        path = SCOPE_PATH % (scope_id,)
        try:
            text = host.read_blob(ref, path)
        except Exception as exc:               # noqa: BLE001 - unknown
            return (SCOPE_UNREAD, scope_id,
                    "%s at %r cannot be read (%s): an unread scope text is not "
                    "the approved one" % (path, ref,
                                          getattr(exc, "code", None) or exc))
        if text is None or text == b"" or text == "":
            return (SCOPE_UNREAD, scope_id, "%s at %r is empty" % (path, ref))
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
                    "starts until the owner re-approves" % (path, ref, scope_id))
    return None


def _refused(target, code, detail, subject):
    return {"target": target.key, "state": "refused", "lane": target.lane,
            "code": code, "subject": subject,
            "detail": "the scope gate refused it: %s" % (detail,)}


def check(governor, target, *, report=None, at=None):
    """None when the item may start; the refusal dict (paged once) otherwise."""
    import closure_scope
    ticket = target.tracker_ticket
    register = governor.register()
    # the scope text the item is ruled under, first: a document that moved
    # withdraws the approval every ruling below stands on
    drift = scope_drift(governor, register)
    if drift is not None:
        code, subject, detail = drift
        return _page(governor, target, code, subject, detail, report, at,
                     ticket=ticket)
    try:
        closure_scope.newest_scope_ruling(register, ticket)
    except closure_scope.ScopeRefused as exc:
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        if code == closure_scope.SCOPE_RULING_MISSING:
            # nothing the owner ruled here: no approved scope to judge against
            return None
        return _page(governor, target, code, ticket,
                     getattr(exc, "detail", None) or str(exc), report, at)
    except Exception as exc:                   # noqa: BLE001 - one refusal
        raise GateRefused("ruling", getattr(exc, "code", None)
                          or ifc.SCHEMA_REFUSED,
                          "the scope rulings cannot be read: %s"
                          % (getattr(exc, "detail", None) or exc)) from None
    text = _text_of(governor, ticket)
    try:
        closure_scope.dispatch_rules(register, ticket, ticket_text=text)
    except closure_scope.ScopeRefused as exc:
        code = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
        return _page(governor, target, code, ticket,
                     getattr(exc, "detail", None) or str(exc), report, at)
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
