#!/usr/bin/env python3
"""A count script whose parts do not add up: one more row than it accounts (PUB-1a).

The per-class split and every accounting part are the correct answer, and the row
count is not: `rows` says 9 where duplicate + contrary + unclassifiable + total
is 8. A count whose own arithmetic fails is not a count, and must never be
registered.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import count_rows  # noqa: E402


def main(argv):
    folder = argv[1]
    with open(os.path.join(folder, "expected.json"), encoding="utf-8") as handle:
        classes = json.load(handle)["classes"]
    answer = count_rows.tally(os.path.join(folder, "rows.jsonl"), classes)
    answer["rows"] = answer["rows"] + 1
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
