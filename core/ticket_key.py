#!/usr/bin/env python3
"""ticket_key — the one shape a ticket key has (PLN-1, CLO-1, AUT-4).

A ticket key is written by the tracker and copied into the ledger, the closure's
scope check and the owner's lines. Two readers had two shapes: the closure
refused a key with a leading zero (`PROJ-01`) and the ledger wrote it, so a
ticket the store holds could not be judged. There is one shape now, here, and
both readers ask it:

  * a capital letter, then letters, digits or underscores, one hyphen, and a
    non-empty suffix of letters or digits -- `PROJ-1`, `PROJ-001`, `TIKE-1234`,
    `DEMO_2-7`, and the store's own `P-A`, which a ticket the ledger already
    writes carries;
  * nothing else: no spaces, no lowercase first letter, no second hyphen, no
    empty suffix.

The number keeps its spelling: `PROJ-01` and `PROJ-1` are two keys, as the
tracker writes two keys, and the store never folds one into the other.

Stdlib only, Python 3.10.
"""
import re

INTERFACE = "TicketKey"
PATTERN = re.compile(r"[A-Z][A-Za-z0-9_]*-[A-Za-z0-9]+")


def is_key(value) -> bool:
    """Is this text a ticket key, in the one shape?"""
    return isinstance(value, str) and PATTERN.fullmatch(value) is not None


def check(value, call, refuse):
    """The value as a key, or `refuse(call, code, text)` with the shape named."""
    if is_key(value):
        return value
    refuse(call, "request_invalid",
           "%r is not a ticket key: one capital letter, then letters, digits or "
           "underscores, one hyphen and letters or digits" % (value,))
