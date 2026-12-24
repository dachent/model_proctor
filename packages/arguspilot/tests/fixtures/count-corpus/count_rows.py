#!/usr/bin/env python3
"""count_rows — the counting script a project registers (PUB-1a).

usage: python count_rows.py <corpus folder>

The folder holds `rows.jsonl` (one JSON object per line) and `expected.json`,
whose `classes` are the declared classes. One JSON object on stdout, exit 0:
`rows`, `per_class`, `duplicate`, `contrary`, `unclassifiable`, `total`.

Each row is accounted exactly once, in this order:

  * a line that is not a JSON object with a non-empty string `id`, `class` and
    `result` is `unclassifiable`;
  * a row whose `id` was already read is `duplicate` (the first row of an id is
    its representative);
  * a representative whose id carries two different `result` values across its
    rows is `contrary`, and is in no class total;
  * a representative whose `class` is not one of the declared classes is
    `unclassifiable`;
  * every other representative counts once, in its class.

So `rows == duplicate + contrary + unclassifiable + total`, always: a script that
drops a row it does not like breaks that sum, and the registration check says so.
"""
import json
import os
import sys


def tally(rows_path, classes):
    ids = {}
    unclassifiable = 0
    duplicates = 0
    rows = 0
    for line in open(rows_path, encoding="utf-8"):
        if not line.strip():
            continue
        rows += 1
        try:
            row = json.loads(line)
        except ValueError:
            unclassifiable += 1
            continue
        if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) and row.get(key)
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
    if len(argv) != 2:
        print("usage: count_rows.py <corpus folder>", file=sys.stderr)
        return 2
    folder = argv[1]
    try:
        with open(os.path.join(folder, "expected.json"), encoding="utf-8") as handle:
            classes = json.load(handle)["classes"]
    except (OSError, ValueError, KeyError) as exc:
        print("the corpus declares no classes: %s" % (exc,), file=sys.stderr)
        return 2
    if not isinstance(classes, list):
        print("the corpus declares no classes", file=sys.stderr)
        return 2
    print(json.dumps(tally(os.path.join(folder, "rows.jsonl"), classes),
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
