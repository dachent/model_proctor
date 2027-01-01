#!/usr/bin/env python3
"""scope_gate — the owner's ruling, its directives, its Go and its scope text, at a start.

AUT-3 and AUT-4 name five refusals at dispatch. This module is the one caller
`closure_scope`'s dispatch rules have in the governor, and
`gov/dispatch._one_target` calls it twice — `check` once, after the readiness
verdict and before anything is leased, and `check_declared` after the plan gate
(on its read of the plan home):

  * **an unwritten directive** — an owner directive of the ticket with no
    write-back row: `directive_unwritten` (AUT-3, 5.1 #33);
  * **an untracked "Go"** — the ticket's own text carries a GO the register does
    not back: `go_untracked` (AUT-3, 5.1 #53);
  * **the owner's hold** — a "do not start <key>" line on the ticket: `go_held`;
  * **a declared path outside the ruled scope** — the item's accepted plan
    declares the paths it will change (its `SCOPE:` lines) and one of them is
    not inside the owner's newest scope ruling: `scope_outside` (AUT-4 R11, 5.1
    #24), and `scope_ruling_missing` for a declared item the owner ruled no
    scope about — `check_declared`, after the plan gate;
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

**What this gate cannot read it does not judge, and one thing it can.** The item's
**change set** has no reader before a start — no diff and no branch content exists
yet, and the frozen `CodeHost` states no diff (its `compare` gives ahead/behind
only) — so what the item will *actually* change stays the merge bar's question,
which holds the PR's `changed_paths` and calls `closure_scope.dispatch_verdict`
with them. What an item **declares** is a fact of the start: its accepted plan's
text carries the paths it says it will change (`SCOPE:` lines, the owner's own
label), and those are compared with the owner's ruled paths by that same
`dispatch_verdict` (plain names) and by coverage of the ruled patterns (declared
patterns). `check_declared` asks it, **after** the plan gate and after the cheap
local gates (`dispatch._one_target`), on the plan gate's own read of the plan
home, so an item that cannot start costs no read and a plan home is read once per
item per tick. An item that declares nothing is not compared — there is nothing
outside to find — it starts as it did before this rule, and the tick's report
names it (`scope_undeclared`). The comparison is over paths only: the owner's Go
and hold words are the ticket's text (`check` asks them there), so a plan that
quotes them is prose, never an instruction. A declaration in syntax the matcher
does not read (brackets, braces) is named in the report too
(`scope_unreadable_pattern`) and is not compared: only what can be shown outside
refuses. A declared pattern whose reach holds a file J-4 protects while its own
front does not sit in a protected place is named as well
(`scope_protected_contained`), and a pattern whose front does is refused.

Stdlib only, Python 3.10.
"""
import os
import re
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
#: The store holds no G0 pin and the base holds the manifest: held, by the
#: ruling's own code (a scope approval that is missing), never a new one.
SCOPE_UNPINNED = "scope_ruling_missing"
SCOPE_UNREAD = "scope_unread"
#: An item that declares no path: not a refusal (nothing was found outside) but
#: the fact that the ruled scope was not compared with anything (AUT-4#2).
SCOPE_UNDECLARED = "scope_undeclared"
#: A declaration in glob syntax the tree's matcher does not read (brackets,
#: braces): named in the tick's report and not compared, so it never refuses.
SCOPE_UNREADABLE_PATTERN = "scope_unreadable_pattern"
#: A declared pattern whose reach holds a path J-4 protects while its own front
#: does not: nothing is shown outside, so it starts and the report states it.
SCOPE_PROTECTED_CONTAINED = "scope_protected_contained"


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


def _require_rulings(register, pin):
    """The pin's 9 rulings must be in the store before it approves a scope (M-9a).

    AUT-2: the manifest and the rulings of 7.1 are imported as one unit, so a
    pin the store can judge with always has them. A `g0_manifest` row whose
    rulings were never imported (a direct importer's row, or a hand-inserted
    one) is not a pin this gate uses: it refuses, naming what is missing,
    rather than reading a scope approval the owner's rulings never backed.
    """
    expected = set(pin.get("ruling_hashes") or {})
    try:
        rows = register.connection().execute(
            "SELECT id FROM rulings WHERE manifest_id=?",
            (pin.get("id"),)).fetchall()
    except Exception as exc:                   # noqa: BLE001 - unreadable
        raise GateRefused("pin", ifc.SCHEMA_REFUSED,
                          "the rulings of the pin cannot be read: %s"
                          % type(exc).__name__) from None
    missing = sorted(expected - {str(row[0]) for row in rows})
    if missing:
        raise GateRefused(
            "pin", ifc.SCHEMA_REFUSED,
            "the pin %s holds %d of the G0 rulings in its import and the store "
            "has %d of them; missing %s: a pin is its rulings too, and the "
            "scopes it names are not approved until they are imported"
            % (pin.get("id"), len(expected), len(expected) - len(missing),
               missing[:3]))


#: The protected base the owner's G0 pin is taken from (AUT-2 R24).
MAIN = "main"


def _ask(governor, ref, cache):
    """`g0_pin.unpinned` for one ref, remembered once per tick."""
    import g0_pin
    key = ("g0_unpinned", ref)
    if isinstance(cache, dict) and key in cache:
        return cache[key]
    answer = g0_pin.unpinned(getattr(governor, "code_host", None), ref)
    if isinstance(cache, dict):
        cache[key] = answer
    return answer


def _at_tip(governor, ref, cache):
    """`g0_pin.at_tip` for one ref, remembered once per tick."""
    import g0_pin
    key = ("g0_manifest_tip", ref)
    if isinstance(cache, dict) and key in cache:
        return cache[key]
    answer = g0_pin.at_tip(getattr(governor, "code_host", None), ref)
    if isinstance(cache, dict):
        cache[key] = answer
    return answer


def _unpinned(governor, target, cache):
    """("held"|"free", detail): is the owner's manifest on either base?

    R24 (`design/HARNESS_V3_PLAN.md:162`): "S2 takes the first commit on `main`
    that holds the manifest". The question is asked of the target's own base
    first -- the history at the ref the item stands on (`g0_pin.unpinned`) --
    and, when that answer is free, of the protected base `main` at its tip: an
    integration branch cut before G0, or a store restored to before the pin,
    must not free a project whose `main` holds the owner's manifest. `main` is
    asked only of a host that states a path's history -- the reader
    `scripts/pin_g0.py` requires to pin at all; a host that states none (the
    frozen `CodeHost` does not require one) has no pin to take. One ref, one
    question per tick: the answer is remembered in the tick's own cache.
    """
    base = str(getattr(target, "base_ref", "") or "")
    verdict, why = _ask(governor, base, cache)
    if verdict != "free" or base == MAIN:
        return verdict, why
    host = getattr(governor, "code_host", None)
    if not callable(getattr(host, "first_commit_with_path", None)):
        return verdict, why
    protected, from_main = _at_tip(governor, MAIN, cache)
    if protected == "held":
        return protected, from_main
    return verdict, why


def _documents(host, ref, scope_ids, cache, files=None):
    """{scope id: (text, why)} at one ref, read once per base per tick.

    The path is the pinned manifest's own (`pin["files"]`); the twelve standard
    paths are the fallback for an import from before the manifest's paths were
    stored, so an owner's manifest that names another path is read where it
    says (M-4).
    """
    key = ("scope_docs", ref)
    if isinstance(cache, dict):
        held = cache.get(key)
        if isinstance(held, dict):
            return held
    files = files if isinstance(files, dict) else {}
    out = {}
    for scope_id in scope_ids:
        path = str(files.get(scope_id) or SCOPE_PATH % (scope_id,))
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


def scope_drift(governor, target, register, cache=None, report=None):
    """(code, subject, detail) for the first scope document that moved, or None.

    The pin's own repository is judged (its slug compared without case, as the
    hosts do), and a pin of ANOTHER repository is named, not silently free: a
    store that pins one repository says nothing that could approve another's
    documents. The text is the target's base ref **now**, and the comparison is
    the pin's digest, through `scope_approved`.
    """
    pin = _pinned(register)
    if pin is None:
        verdict, why = _unpinned(governor, target, cache)
        if verdict == "held":
            return (SCOPE_UNPINNED, "manifest", why)
        if report is not None:
            fact = {"code": "g0_unpinned", "subject": "manifest",
                    "detail": why}
            # M-5: the tick's own report is what survives a tick (the dispatch
            # body is replaced after the gate runs); the dispatch copy stays
            # for the gate's direct callers, whose report is the dispatch body
            named = getattr(report, "named", None)
            if isinstance(named, list):
                named.append(dict(fact))
            facts = getattr(report, "dispatch", None)
            if not isinstance(facts, dict):
                facts = {}
                report.dispatch = facts
            dispatch_named = facts.setdefault("named", [])
            if isinstance(dispatch_named, list):
                dispatch_named.append(dict(fact))
        return None
    scopes = pin.get("scopes") or {}
    if not isinstance(scopes, dict) or not scopes:
        return None
    target_repo = str(getattr(target, "repo", "") or "").strip()
    pin_repo = str(pin.get("repo") or "").strip()
    if target_repo.casefold() != pin_repo.casefold():
        # AUT-2 R20: a target repository that holds a G0 manifest of its own
        # and has no pin FOR ITSELF is held, whatever other pin the store
        # carries -- another repository's approval says nothing about its
        # scopes, and the unpinned question is asked of the target's base.
        verdict, why = _unpinned(governor, target, cache)
        if verdict == "held":
            return (SCOPE_UNPINNED, "manifest", why)
        # a pin of ANOTHER repository is named, not silently free: the tick's
        # own facts say which pin judged nothing here, and the start is not
        # refused (the pinned node: another repository's pin is not judged)
        facts = getattr(report, "named", None)
        if isinstance(facts, list):
            facts.append({"code": "g0_other_repository", "subject": pin_repo,
                          "detail": "the G0 pin is %r at %s; the target is %r, "
                                    "which that pin says nothing about"
                                    % (pin_repo, pin.get("sha"), target_repo)})
        return None
    _require_rulings(register, pin)
    ref = str(getattr(target, "base_ref", "") or "")
    host = governor.code_host
    if host is None or not ref:
        return (SCOPE_UNREAD, "base",
                "the target states no base ref to read the scope documents at, "
                "or the governor has no code host")
    documents = _documents(host, ref, sorted(scopes), cache,
                           pin.get("files") or {})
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


# -- what the item declares (AUT-4 R11) -----------------------------------

def _declared_paths(text, ticket):
    """The paths a plan declares: every `SCOPE:` line, both label spellings.

    The parse is `owner_lines`'s and `closure_scope`'s — the two the owner's
    ruling is read with (`closure_scope.ruled_scope`) — so a plan and a ruling
    cannot disagree about what a `SCOPE:` line says. A line that names another
    ticket is not this item's declaration, and the two readers are **unioned**:
    the plain form is read by both, the emphasised one (`**SCOPE:**`) by the
    label reader alone, so a plan carrying one of each declares both.
    """
    import closure_scope
    import owner_lines
    values = [act.value for act in owner_lines.acts_in_text(text, whole=False)
              if act.kind == "SCOPE"
              and (act.ticket is None or str(act.ticket) == str(ticket))]
    for value in closure_scope.scope_from_text(text):
        if value not in values:
            values.append(value)
    out = []
    for value in values:
        out.extend(_kept_paths(value))
    return out


def _masked(value):
    """The value with every comma inside `{}` or `[]` replaced by `_MASK`.

    A brace or bracket expression holds commas that belong to one name, not
    separators between names: `docs/{a,b,c}.md` is one declaration.
    """
    out = []
    depth = 0
    for char in str(value or ""):
        if char in "{[":
            depth += 1
        elif char in "}]" and depth:
            depth -= 1
        elif char == "," and depth:
            char = _MASK
        out.append(char)
    return "".join(out)


def _kept_paths(value):
    """The paths one `SCOPE:` value names, a brace expression kept in one piece.

    The splitter is the owner's (`owner_lines.scope_paths`: its commas, each
    trimmed); only the commas inside `{}`/`[]` are masked before it and put back
    after, so the middle member of `docs/{a,b,c}.md` is never a path of its own.
    """
    import owner_lines
    return [one.replace(_MASK, ",") for one in
            owner_lines.scope_paths(_masked(value))]


def _spelling(name):
    """One spelling of a path or a pattern: `closure_scope`'s own normaliser.

    W-2/AK-4's rule ("a path has one spelling") is `closure_scope._normal_path`'s:
    case, `./`, `\\` and a doubled separator are not a different path, and a
    Windows filesystem keeps no trailing dot or space. Calling it is the reuse;
    a copy here would be the second rule.
    """
    import closure_scope
    return closure_scope._normal_path(name)


def _absolute(name):
    """A name that starts at a root: outside, and never compared."""
    text = str(name or "")
    return (text.startswith(("/", "\\"))
            or re.match(r"^[A-Za-z]:[\\/]", text) is not None)


def _climbs(name):
    """A name with a `..` segment: outside, and never compared."""
    return ".." in _spelling(name).split("/")


def _is_pattern(name):
    """A declared name that claims a set of paths rather than one file."""
    return any(char in str(name) for char in "*?")


#: Glob syntax the tree's one matcher does not know (`decisions.glob_to_regex`
#: reads `*`, `**` and `?` only). A declaration carrying one of these is not
#: compared and is not guessed at: it is named in the tick's report.
_UNREADABLE = "[]{}"
#: The placeholder a comma inside a brace expression travels the owner's splitter
#: under: no path holds it, and it is put back at once (`_kept_paths`).
_MASK = "\x01"


def _unreadable(name):
    """A declared name whose syntax this tree's matcher cannot read."""
    return any(char in str(name) for char in _UNREADABLE)


def _fixed_front(pattern):
    """The folder a declared pattern's literal prefix already fixes.

    `docs/**` and `docs/*.md` fix `docs`; `docs/x*.py` fixes `docs`; `*.py` and
    `**` fix the root (`""`).
    """
    head = re.split(r"[*?]", pattern, maxsplit=1)[0]
    if head.endswith("/"):
        return head.rstrip("/")
    return head.rsplit("/", 1)[0] if "/" in head else ""


def _single_level(pattern):
    """A pattern whose wildcards stay inside one folder's last segment."""
    return "**" not in pattern


def _suffix(pattern):
    """The literal end of a single-level pattern's last segment (`*.md` -> `.md`)."""
    return re.split(r"[*?]", pattern.rpartition("/")[2])[-1]


def _one_level_ending(entry):
    """The literal ending a ruling proves for one folder's files, or None.

    Only `<literal folder>/*<literal ending>` is such a proof: the ruling's last
    segment is one `*` and a literal ending, so every path it names is a file of
    that folder ending with that text and nothing else constrains the name.
    `docs/a*.md` proves nothing of the sort (`docs/b.md` is outside it), and
    `docs/?.md` constrains the name's length instead of its ending. A folder
    that carries a wildcard is no proof either: `d*s/*.md` names other folders.
    """
    folder, _sep, last = entry.rpartition("/")
    if last.count("*") != 1 or not last.startswith("*"):
        return None
    if any(char in folder for char in "*?"):
        return None
    ending = last[1:]
    return None if any(char in ending for char in "*?") else ending


def _covers(entry, pattern):
    """Does one ruled pattern provably cover every path a declared one names?

    Three shapes, and each is a proof: the same pattern; a ruled `<folder>/**`
    standing above the declaration's fixed front part (every path the declaration
    can name starts with that front, so it is under the folder); and a ruled
    `<literal folder>/*<literal ending>` covering a declaration of that same
    literal folder whose own literal suffix ends with the ending — one folder's
    `*`-files, all of which end that way. A ruled `docs/*` covers `docs/note.md`
    and **not** `docs/**`; `docs/*.md` covers `docs/a*.md` and **not** `docs/*`;
    a ruling that letters its names (`docs/a*.md`) or counts their characters
    (`docs/?.md`) proves nothing about a wider declaration. Both sides are read
    in one spelling (`_spelling`), so a Windows or `./` spelling of either is the
    same pattern.
    """
    entry = _spelling(entry)
    pattern = _spelling(pattern)
    if entry == pattern:
        return True
    if entry.endswith("/**"):
        folder = entry[:-3]
        if not folder:
            return True                   # `**` is every path
        front = _fixed_front(pattern)
        return front == folder or front.startswith(folder + "/")
    ending = _one_level_ending(entry)
    if ending is not None and _single_level(pattern):
        folder = pattern.rpartition("/")[0]
        if not any(char in folder for char in "*?") \
                and folder == entry.rpartition("/")[0]:
            return _suffix(pattern).endswith(ending)
    return False


def _protected_front(pattern):
    """The fixed front a declared pattern shares with a protected place, or None.

    J-4's places are `closure_scope._protected_path`'s answer, and a front is a
    folder: the question is whether a path *under* that folder is protected —
    which is how `.github/workflows` is a place and `.github` is not. The front's
    own entry is a folder, so its answer is read one path below it.
    """
    import closure_scope
    front = _fixed_front(_spelling(pattern))
    probe = (front + "/x") if front else "x"
    return front if closure_scope._protected_path(probe) else None


def _named_pattern(pattern, ruled):
    """Does the ruling name this declaration literally (J-4's only exception)?

    A scope entry that is the declaration itself names it, and a scope entry with
    no glob that is the declaration's fixed front names the place it stays in.
    Anything else is a wildcard reaching a workflow, verification or a frozen
    file, which J-4 does not let a wildcard do.
    """
    text = _spelling(pattern)
    front = _fixed_front(text)
    for entry in ruled:
        entry = _spelling(entry)
        if entry == text:
            return True
        if any(char in entry for char in "*?"):
            continue
        if front and entry == front:
            return True
    return False


#: One path under the place `closure_scope._protected_path` protects by prefix.
#: A declaration that can name it can name a workflow: J-4's reach, which the
#: report states and does not refuse.
WORKFLOW_PROBE = ".github/workflows/ci.yml"


def _protected_reached(patterns):
    """[(pattern, the protected paths it reaches)] for the declarations that do.

    The frozen files are `closure_scope`'s own list; the workflows place is read
    by one path under it, the same way `_protected_front` reads the front.
    """
    import closure_scope
    import decisions
    out = []
    for one in patterns:
        reached = [path for path in closure_scope._frozen_files()
                   if decisions.in_scope(path, [one])]
        if decisions.in_scope(WORKFLOW_PROBE, [one]):
            reached.append(WORKFLOW_PROBE)
        if reached:
            out.append((one, reached))
    return out


def _outside(register, ticket, names):
    """(code, detail) for the first declaration this gate will not admit, or None.

    A name that starts at a root or climbs with `..` is outside without being
    compared to anything. A plain name is compared by the shared engine
    (`closure_scope.dispatch_verdict`, the call the merge bar makes), in one
    spelling. A **pattern** is compared by coverage: the shared engine matches
    the pattern's *text* against the ruled globs, which says nothing about the
    set of paths the pattern names — `docs/*` matches the string `docs/**` while
    refusing `docs/sub/note.md`, a member of it — so a pattern is inside only
    when one ruled pattern provably covers all of it (`_covers`).

    Only paths are compared. The owner's Go and hold words are the ticket's
    (`check` asks them there, on the ticket's own text), so the shared call is
    handed no text at all: a plan that quotes "do not start" or a Go example is
    declaring paths, and prose in a plan is not an instruction. A pattern whose
    fixed front stays inside a place a wildcard may not reach (J-4) is refused
    like the plain name, unless the ruling names it.
    """
    import closure_scope
    absolute = [one for one in names if _absolute(one)]
    if absolute:
        return (closure_scope.SCOPE_OUTSIDE,
                "%d declared name(s) start at a root, so no ruled scope covers "
                "them: %s" % (len(absolute), absolute))
    climbing = [one for one in names if _climbs(one)]
    if climbing:
        return (closure_scope.SCOPE_OUTSIDE,
                "%d declared name(s) climb out of the tree with '..': %s"
                % (len(climbing), climbing))
    plain = [_spelling(one) for one in names if not _is_pattern(one)]
    patterns = [one for one in names if _is_pattern(one)]
    if plain:
        try:
            closure_scope.dispatch_verdict(register, ticket, scope_ruling=None,
                                           changed=list(plain))
        except closure_scope.ScopeRefused as exc:
            return (getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                    getattr(exc, "detail", None) or str(exc))
    if patterns:
        ruled, _row = closure_scope.ruled_scope(register, None, ticket=ticket)
        protected = [one for one in patterns
                     if _protected_front(one)
                     and not _named_pattern(one, ruled)]
        if protected:
            return (closure_scope.SCOPE_OUTSIDE,
                    "%d declared pattern(s) stay inside a place a wildcard may "
                    "not reach (J-4: a workflow, verification or a frozen file) "
                    "and the ruling does not name them literally: %s"
                    % (len(protected), protected))
        uncovered = [one for one in patterns
                     if not any(_covers(entry, one) for entry in ruled)]
        if uncovered:
            return (closure_scope.SCOPE_OUTSIDE,
                    "%d declared pattern(s) name more than the ruled scope of %s "
                    "covers: %s (the ruled paths: %s)"
                    % (len(uncovered), ticket, uncovered, list(ruled)))
    return None


def _fact(report, code, target, ticket, detail):
    """One record in the tick's own report: the copy that survives the tick, and
    the one a caller reading the dispatch body sees."""
    fact = {"code": code, "subject": str(ticket), "target": target.key,
            "detail": detail}
    named = getattr(report, "named", None)
    if isinstance(named, list):
        named.append(dict(fact))
    facts = getattr(report, "dispatch", None)
    if not isinstance(facts, dict):
        facts = {}
        report.dispatch = facts
    dispatch_named = facts.setdefault("named", [])
    if isinstance(dispatch_named, list):
        dispatch_named.append(dict(fact))


def _undeclared(report, target, ticket):
    """Name an item that declares no path in the tick's own record (AUT-4#2).

    One fact per target per tick, and no page: nothing was found outside, so the
    owner has nothing to answer — the fact is that the ruled scope was not
    compared with anything.
    """
    _fact(report, SCOPE_UNDECLARED, target, ticket,
          "the item declares no path, so the ruled scope of %s is not compared "
          "with it before the start" % (ticket,))


def _unreadable_declaration(report, target, ticket, names):
    """Name the declared syntax this gate cannot read, once, and page nobody.

    A bracket or a brace is not in the tree's glob grammar, so nothing can be
    shown about the paths it names — and nothing is guessed at. The item starts
    as it did at the base; the report carries the words that were not read.
    """
    _fact(report, SCOPE_UNREADABLE_PATTERN, target, ticket,
          "%d declared name(s) use glob syntax this tree's matcher does not read "
          "(%s), so the ruled scope of %s is not compared with them"
          % (len(names), names, ticket))


def _contained_declaration(report, target, ticket, names):
    """Name a declared pattern whose reach holds a file J-4 protects (no page).

    Refusing it is not possible: its fixed front is not inside a protected place,
    so no path of it is shown outside. The owner is told the reach instead — what
    the run actually changes stays the merge bar's question.
    """
    patterns = [one for one in names if _is_pattern(one)]
    reached = _protected_reached(patterns) if patterns else []
    if not reached:
        return
    _fact(report, SCOPE_PROTECTED_CONTAINED, target, ticket,
          "%d declared pattern(s) reach a path a wildcard may not change (J-4: a "
          "workflow, verification or a frozen file): %s"
          % (len(reached), ["%s -> %s" % (one, paths) for one, paths in reached]))


def check_declared(governor, target, plan, *, report=None, at=None):
    """AUT-4#2: an item whose declared paths fall outside the ruled scope does not start.

    `dispatch._one_target` calls this **after** the plan gate and after the cheap
    local gates (the lane view, the cap, holds, the seat): an item that cannot
    start costs no read, and the text judged here is the plan gate's own read
    (`wiring.plan`'s `body`) — this gate never reads the plan home a second time.
    `None` when the item may start; the refusal dict (paged once) otherwise. A
    plan that declares no path is not compared, and the tick's report names it;
    a declaration in syntax the matcher does not read is named there too and is
    not compared, so only what can be shown outside refuses.
    """
    import closure_scope
    ticket = target.tracker_ticket
    body = (plan or {}).get("body") if isinstance(plan, dict) else None
    text = body if isinstance(body, str) else ""
    names = _declared_paths(text, ticket) if text.strip() else []
    unreadable = [one for one in names if _unreadable(one)]
    if unreadable and report is not None:
        _unreadable_declaration(report, target, ticket, unreadable)
    names = [one for one in names if not _unreadable(one)]
    if not names:
        if report is not None and not unreadable:
            _undeclared(report, target, ticket)
        return None
    register = governor.register()
    try:
        refusal = _outside(register, ticket, names)
    except closure_scope.ScopeRefused as exc:
        refusal = (getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                   getattr(exc, "detail", None) or str(exc))
    if refusal is None:
        if report is not None:
            _contained_declaration(report, target, ticket, names)
        return None
    code, detail = refusal
    return _page(governor, target, code, ticket, detail, report, at)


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
        disputed = closure_scope.disputed_ruling(register, ticket,
                                                 ticket_text=text)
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
    drift = scope_drift(governor, target, register, cache=cache, report=report)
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
