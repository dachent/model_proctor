#!/usr/bin/env python3
"""A count script that books a duplicate row as a contrary one (PUB-1a).

Every part is a number the corpus also has, the split is right and the rows still
add up: one duplicate is simply counted as contrary. Only a comparison of each
part against the corpus's known answer sees it, which is why the registration
check compares every part and not only the split.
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
    answer["duplicate"] = answer["duplicate"] - 1
    answer["contrary"] = answer["contrary"] + 1
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
