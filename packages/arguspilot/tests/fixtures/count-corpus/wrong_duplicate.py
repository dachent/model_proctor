#!/usr/bin/env python3
"""A count script that counts rows, not ids: the duplicate row twice (PUB-1a).

usage: python wrong_duplicate.py <rows.jsonl> <classes.txt>

Kept as the red twin of the registration check: the total is too high and the
per-class split counts the duplicate, so it must never be registered.
"""
import json
import sys


def main(argv):
    classes = [line.strip() for line in open(argv[2], encoding="utf-8")
               if line.strip()]
    per_class = {}
    unclassifiable = 0
    rows = 0
    for line in open(argv[1], encoding="utf-8"):
        if not line.strip():
            continue
        rows += 1
        try:
            row = json.loads(line)
        except ValueError:
            unclassifiable += 1
            continue
        if not isinstance(row, dict) or row.get("class") not in classes:
            unclassifiable += 1
            continue
        per_class[row["class"]] = per_class.get(row["class"], 0) + 1
    print(json.dumps({"rows": rows, "per_class": per_class, "duplicate": 0,
                      "contrary": 0, "unclassifiable": unclassifiable,
                      "total": sum(per_class.values())}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
