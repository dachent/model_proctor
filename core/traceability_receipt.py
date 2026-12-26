#!/usr/bin/env python3
"""traceability_receipt — the one receipt: a live run's record for a part no test
can hold (plan 4.3 S11f, plan 5/5.1).

S11f gives every in-scope AT three outcomes: green in the final run, a host
**receipt**, or deferred live (3.8). A receipt is the second class, and it names
four things -- what ran (`receipt`, with the run, PR or ruleset id in its own
words), the step that ran it (`step`), the revision it ran on (`revision`), and
the changes that void it (`voided_by`). A receipt that names fewer is refused by
name, so the class is never a place to hide an id or a part.

**What voids a receipt.** The standing rule is one rule for every reader:

  * a `voided_by` entry that is a **path** voids the receipt when that path
    changed between `revision` and this head; an unreadable `changed_since`, or a
    revision this repository does not hold, voids it too -- a receipt the report
    cannot check is never printed as standing;
  * a `voided_by` entry written `setting:<name>` names a **setting** the report
    cannot re-read from the tree (a ruleset, a tracker condition). It voids the
    receipt by that name: the December read stands only until someone looks
    again, and the report does not pretend to know.

Stdlib only, Python 3.10.
"""

INTERFACE = "TraceabilityReceipt"
REQUIRED = ("receipt", "step", "revision", "voided_by")
SETTING = "setting:"


def entries(row):
    """The voiding entries of a receipt as a list of strings."""
    voided = (row or {}).get("voided_by") or []
    if not isinstance(voided, (list, tuple)):
        voided = [voided]
    return [str(one) for one in voided if str(one).strip()]


def subject(row):
    """The receipt's own name, with the id(s) it answers for when it has them."""
    row = row or {}
    name = str(row.get("receipt") or "a receipt")
    ids = str(row.get("ids") or "").strip()
    return "%s [%s]" % (name, ids) if ids else name


def problems(row):
    """Every field a receipt is missing, by name; [] for a receipt that has them."""
    out = []
    for name in REQUIRED:
        value = (row or {}).get(name)
        if not value or (isinstance(value, (list, tuple)) and not value):
            out.append(name)
    return out


def settings(row):
    """The `setting:<name>` entries: conditions the report cannot read."""
    return [one for one in entries(row) if one.startswith(SETTING)]


def files(row):
    """The file paths a receipt is voided by (everything not a setting)."""
    return [one for one in entries(row) if not one.startswith(SETTING)]


def standing(row, changed_since=None):
    """(void, why): a receipt stands only while nothing it names has moved."""
    missing = problems(row)
    if missing:
        return True, ("%s: a receipt needs %s"
                      % (subject(row), ", ".join(missing)))
    names = settings(row)
    if names:
        return True, ("%s: %s is a setting this report cannot re-read, so the "
                      "receipt is not shown standing"
                      % (subject(row),
                         names[0][len(SETTING):] or names[0]))
    revision = str(row.get("revision") or "")
    if changed_since is None:
        return True, ("%s: the changes since %s cannot be read, so the receipt "
                      "is not shown standing" % (subject(row), revision))
    try:
        changed = changed_since(revision)
    except Exception as exc:                   # noqa: BLE001 - unreadable is void
        return True, ("%s: the changes since %s cannot be read (%s: %s)"
                      % (subject(row), revision, type(exc).__name__,
                         str(exc)[:120]))
    if changed is None:
        return True, ("%s: revision %s is not in this repository, so the receipt "
                      "is not shown standing" % (subject(row), revision))
    touched = sorted(set(files(row)) & set(changed or ()))
    if touched:
        return True, ("%s: a file the receipt names changed since %s: %s"
                      % (subject(row), revision, touched))
    return False, ""


def detail(row):
    """A receipt's one line: what ran, on which revision, and what voids it."""
    return "%s (%s, revision %s; void if %s changes)" % (
        row.get("receipt"), row.get("step"), row.get("revision"),
        ", ".join(entries(row)))
