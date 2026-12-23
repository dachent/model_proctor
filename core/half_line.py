#!/usr/bin/env python3
"""The one rule for a half last line, on bytes, before any decoding.

A host log grows line by line and may be cut anywhere, also inside a multi-byte
character. With `half_ok`, the bytes after the last newline are dropped when they
are no complete JSON line (not UTF-8, or not JSON); a cut inside a multi-byte
character is then an ordinary half line, and a file whose only line is half has
zero records. A complete JSON line without a trailing newline is a line.
Python 3.10, standard library only.
"""
import json


def usable_bytes(raw, half_ok):
    """`raw`, or `raw` without its half last line when `half_ok`."""
    if not half_ok or not raw or raw.endswith(b"\n"):
        return raw
    cut = raw.rfind(b"\n") + 1
    tail = raw[cut:]
    if not tail.strip():
        return raw
    try:
        json.loads(tail.decode("utf-8"))
    except RecursionError:
        return raw                      # a complete line the reader will name
    except (UnicodeError, ValueError):
        return raw[:cut]
    return raw
