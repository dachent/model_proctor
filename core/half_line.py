#!/usr/bin/env python3
"""The one rule for a half last line, on bytes, before any decoding.

A host log grows line by line and may be cut anywhere, also inside a multi-byte
character. With `half_ok`, the bytes after the last newline are dropped when they
are no complete JSON line (not UTF-8, or not JSON); a cut inside a multi-byte
character is then an ordinary half line, and a file whose only line is half has
no records. A complete JSON line without a trailing newline is a line.

A byte-order mark at the start is not data: it is stripped **before** this rule,
so a BOM followed by one complete line is one line and not a half one. The
callers that need to say what was dropped (`split`'s second value) name it; the
capture calls it a problem and the pass a note.
Python 3.10, standard library only.
"""
import json

#: A byte-order mark is not data.
BOM = b"\xef\xbb\xbf"


def split(raw, half_ok):
    """`(usable, dropped)`: `raw` without its BOM, less its half last line."""
    if not raw:
        return raw, b""
    body = raw[len(BOM):] if raw.startswith(BOM) else raw
    if not half_ok or not body or body.endswith(b"\n"):
        return body, b""
    cut = body.rfind(b"\n") + 1
    tail = body[cut:]
    if not tail.strip():
        return body, b""
    try:
        json.loads(tail.decode("utf-8"))
    except RecursionError:
        return body, b""                # a complete line the reader will name
    except (UnicodeError, ValueError):
        return body[:cut], tail
    return body, b""


def usable_bytes(raw, half_ok):
    """`raw` without its BOM, or without its half last line when `half_ok`."""
    return split(raw, half_ok)[0]
