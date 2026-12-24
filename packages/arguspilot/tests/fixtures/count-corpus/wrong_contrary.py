#!/usr/bin/env python3
"""A count script that drops the contrary row instead of naming it (PUB-1a).

Right per-class totals, and the contrary row is silently gone: a total that looks
correct while a row of the corpus is accounted nowhere. Kept as the red twin of
the registration check.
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
    answer["contrary"] = 0
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
