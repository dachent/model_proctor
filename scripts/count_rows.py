#!/usr/bin/env python3
"""count_rows — the harness's own audit count, by script (PUB-1a).

The contract is `packages/arguspilot/counts.py`'s docstring, and this script is
the one registered against the control corpus (`docs/controls/count-corpus`):
each row is accounted exactly once, in this order —

  * a line that is not a JSON object with a non-empty string `id`, `class` and
    `result` is `unclassifiable`;
  * a row whose `id` was already read is `duplicate`; the first row of an id is
    its representative;
  * a representative whose id carries two different `result` values across its
    rows is `contrary`, and is in no class total;
  * a representative whose `class` is not a declared class is `unclassifiable`;
  * every other representative counts once, in its class.

`rows == duplicate + contrary + unclassifiable + total`, always. The answer is
one JSON object on stdout.

    python -I count_rows.py <rows.jsonl> <classes.txt>

Stdlib only, Python 3.10.
"""
import json
import sys
import unicodedata


def _no_duplicate_keys(pairs):
    """A JSON object that states the same key twice is no row (r43).

    `packages/arguspilot/counts.py`'s `count_rows` refuses it the same way, and
    so does the corpus's own `count_rows.py`: the rule is one, carried here
    because this script runs with a copy of the rows and nothing else of the
    tree on its path.
    """
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key %r" % (key,))
        out[key] = value
    return out


#: The default-ignorable code points of Unicode; a text of only these is
#: visually empty (`packages/arguspilot/counts.py`'s `DEFAULT_IGNORABLE`).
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


def _usable(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(name), str) and _visible(row.get(name))
                    for name in ("id", "class", "result")))


def count(lines, classes):
    """The four shapes and the class totals, in the contract's own order."""
    answer = {"rows": 0, "per_class": {}, "duplicate": 0, "contrary": 0,
              "unclassifiable": 0, "total": 0}
    order = []
    by_id = {}
    unclassifiable = 0
    for line in lines:
        if not _visible(line):
            continue
        answer["rows"] += 1
        try:
            row = json.loads(line, object_pairs_hook=_no_duplicate_keys,
                             parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            unclassifiable += 1
            continue
        if not _usable(row):
            unclassifiable += 1
            continue
        key = row["id"]
        if key not in by_id:
            by_id[key] = []
            order.append(key)
        by_id[key].append(row)
    for key in order:
        rows = by_id[key]
        results = {row["result"] for row in rows}
        answer["duplicate"] += len(rows) - 1
        if len(results) > 1:
            # the representative is contrary, and in no class total; its later
            # rows are the duplicates already counted
            answer["contrary"] += 1
            continue
        representative = rows[0]
        if representative["class"] not in classes:
            # the representative alone is unclassifiable: its later rows are the
            # duplicates already counted, and counting them again broke
            # rows == duplicate + contrary + unclassifiable + total (r30)
            unclassifiable += 1
            continue
        answer["per_class"][representative["class"]] = \
            answer["per_class"].get(representative["class"], 0) + 1
        answer["total"] += 1
    answer["unclassifiable"] = unclassifiable
    return answer


def main(argv):
    if len(argv) != 2:
        print("usage: count_rows.py <rows.jsonl> <classes.txt>", file=sys.stderr)
        return 2
    try:
        with open(argv[0], encoding="utf-8") as handle:
            lines = _lines(handle.read())
        with open(argv[1], encoding="utf-8") as handle:
            classes = [line.strip() for line in _lines(handle.read())
                       if _visible(line)]
    except OSError as exc:
        print("count_rows: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2
    print(json.dumps(count(lines, classes), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
