#!/usr/bin/env python3
"""A count script whose parts do not add up: one more row than it accounts (PUB-1a).

usage: python wrong_sum.py <rows.jsonl> <classes.txt>

The split and every accounting part are right and `rows` says one more than the
parts add up to. A count whose own arithmetic fails is not a count.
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
    answer["rows"] = answer["rows"] + 1
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
