#!/usr/bin/env python3
"""A count script that books a duplicate row as a contrary one (PUB-1a).

usage: python wrong_category.py <rows.jsonl> <classes.txt>

Every part is a number the corpus also has, the split is right and the rows still
add up: one duplicate is simply booked as contrary. Only a comparison of each part
against the corpus's known answer sees it.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import count_rows  # noqa: E402


def main(argv):
    classes = [line.strip() for line in open(argv[2], encoding="utf-8")
               if line.strip()]
    answer = count_rows.tally(argv[1], classes)
    answer["duplicate"] = answer["duplicate"] - 1
    answer["contrary"] = answer["contrary"] + 1
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
