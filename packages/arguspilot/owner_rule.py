#!/usr/bin/env python3
"""owner_rule — the one reader of the owner's acceptance ruling (AUT-7, S6 R8).

Plan S6 R8: "the owner's verbatim rule is carried as an acceptance item of its
ticket". It does **not** say every ticket has one. A definitional ruling
(question, candidates, a registered measurement) belongs to a ticket when its
question names the ticket's key as a word, or when its owner-verbatim words are
one of the ticket's acceptance items. At most one may fit; two are refused by
name, and an unreadable register refuses.

`NONE` is the proof that the register holds no ruling for this ticket. Only this
reader makes it: `ClosureRecord.issue`, `is_current` and `DoneGate.ask/close`
accept it in place of a ruling id, and a ruling that appears after the ask makes
the record stale when the reader is asked again.

Stdlib only, Python 3.10.
"""
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = Path(__file__).resolve().parents[1]
for _path in (str(_REPO / "core"), str(_HERE)):
    if str(_path) not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402


class _NoneProved:
    """The register was read and holds no ruling for the ticket."""

    __slots__ = ()

    def __repr__(self):
        return "<no owner ruling>"


NONE = _NoneProved()


def _names(question, key):
    """Does the question name the ticket's key as a word, not as a substring?"""
    return re.search(r"(?<![A-Za-z0-9_-])%s(?![A-Za-z0-9_-])"
                     % re.escape(str(key)), str(question or "")) is not None


def for_ticket(governor, ticket, items):
    """`found` (one id), `none` (`NONE`), `ambiguous` or `unreadable`."""
    conn = governor.store().connection()
    try:
        rows = conn.execute("SELECT id, question, owner_verbatim FROM "
                            "definitional_rulings ORDER BY rowid DESC").fetchall()
    except Exception as exc:                   # noqa: BLE001 - unreadable register
        return {"state": "unreadable", "code": ifc.SCHEMA_REFUSED,
                "detail": "the definitional rulings cannot be read: %s"
                          % (str(exc)[:200],)}
    words = [str(one) for one in items or ()]
    import definitional
    reader = definitional.Definitional(governor.register())
    fits = []
    for row in rows:
        text = str(row["owner_verbatim"] or "")
        if text not in words and not _names(row["question"], ticket):
            continue
        try:
            reader.acceptance_text(str(row["id"]))
        except Exception:                      # noqa: BLE001 - not this reader's
            continue
        if str(row["id"]) not in fits:
            fits.append(str(row["id"]))
    if len(fits) > 1:
        return {"state": "ambiguous", "ids": fits,
                "detail": "two owner rulings fit this ticket: %s"
                          % (", ".join(sorted(fits)),)}
    if not fits:
        return {"state": "none", "proof": NONE}
    return {"state": "found", "ruling_id": fits[0]}
