#!/usr/bin/env python3
"""count_rows — the counting script a project registers (PUB-1a).

usage: python count_rows.py <rows.jsonl> <classes.txt>

`classes.txt` holds one declared class per line. One JSON object on stdout, exit
0: `rows`, `per_class`, `duplicate`, `contrary`, `unclassifiable`, `total`.

Each row is accounted exactly once, in this order:

  * a line that is not a JSON object with a non-empty string `id`, `class` and
    `result` is `unclassifiable`;
  * a row whose `id` was already read is `duplicate` (the first row of an id is
    its representative);
  * a representative whose id carries two different `result` values across its
    rows is `contrary`, and is in no class total;
  * a representative whose `class` is not a declared class is `unclassifiable`;
  * every other representative counts once, in its class.

So `rows == duplicate + contrary + unclassifiable + total`, always: a script that
drops a row it does not like breaks that sum, and the registration check says so.
"""
import json
import sys
import unicodedata


def _no_duplicate_keys(pairs):
    """A JSON object that states the same key twice is no row (r43).

    The same rule as `packages/arguspilot/counts.py` and the shipped
    `scripts/count_rows.py`: carried here because a candidate runs with a copy of
    the rows and nothing else of the tree on its path.
    """
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key %r" % (key,))
        out[key] = value
    return out


#: The default-ignorable code points of Unicode; a text of only these is
#: visually empty (counts.py's DEFAULT_IGNORABLE, the same rule here).
DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)


def _visible(text):
    """One visible character, or the field is empty (r45, r48; counts.py's rule).

    U+2800 BRAILLE PATTERN BLANK is a symbol (category So) that draws nothing,
    on no Z*/C* or default-ignorable list, so it is named here.
    """
    for char in str(text or ""):
        point = ord(char)
        if point == 0x2800:
            continue
        if any(low <= point <= high for low, high in DEFAULT_IGNORABLE):
            continue
        if unicodedata.category(char)[0] in ("Z", "C"):
            continue
        return True
    return False


def _lines(text):
    """Lines at LF only; a CR before it belongs to the end (r45)."""
    if text.startswith(chr(0xFEFF)):
        text = text[1:]
    if not text:
        return []
    rows = text.split(chr(10))
    if rows and rows[-1] == "":
        rows.pop()
    return [one[:-1] if one.endswith(chr(13)) else one for one in rows]


def _reject_constant(name):
    """NaN, Infinity and -Infinity are no JSON (RFC 8259), r45."""
    raise ValueError("%s is not a JSON value" % (name,))


def tally(rows_path, classes):
    ids = {}
    unclassifiable = 0
    duplicates = 0
    rows = 0
    with open(rows_path, encoding="utf-8") as handle:
        lines = _lines(handle.read())
    for line in lines:
        if not _visible(line):
            continue
        rows += 1
        try:
            row = json.loads(line, object_pairs_hook=_no_duplicate_keys,
                             parse_constant=_reject_constant)
        except ValueError:
            unclassifiable += 1
            continue
        if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) and _visible(row.get(key))
                for key in ("id", "class", "result")):
            unclassifiable += 1
            continue
        known = ids.get(row["id"])
        if known is None:
            ids[row["id"]] = {"class": row["class"], "results": {row["result"]}}
            continue
        duplicates += 1
        known["results"].add(row["result"])
    contrary = 0
    per_class = {}
    for one in ids.values():
        if len(one["results"]) > 1:
            contrary += 1
        elif one["class"] not in classes:
            unclassifiable += 1
        else:
            per_class[one["class"]] = per_class.get(one["class"], 0) + 1
    return {"rows": rows, "per_class": per_class, "duplicate": duplicates,
            "contrary": contrary, "unclassifiable": unclassifiable,
            "total": sum(per_class.values())}


def main(argv):
    if len(argv) != 3:
        print("usage: count_rows.py <rows.jsonl> <classes.txt>", file=sys.stderr)
        return 2
    with open(argv[2], encoding="utf-8") as handle:
        classes = [line.strip() for line in _lines(handle.read())
                   if _visible(line)]
    print(json.dumps(tally(argv[1], classes), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
