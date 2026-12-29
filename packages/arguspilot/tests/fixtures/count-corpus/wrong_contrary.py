#!/usr/bin/env python3
"""A count script that drops the contrary row instead of naming it (PUB-1a).

usage: python wrong_contrary.py <rows.jsonl> <classes.txt>

Right per-class totals, and the contrary row is silently gone: a total that looks
correct while a row of the corpus is accounted nowhere.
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
    answer["contrary"] = 0
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
