#!/usr/bin/env python3
"""time_pair -- the registered timing script of a performance claim.

It is started by `core/definitional.py`'s measurement runner: `-I`, in an empty
working folder that holds only this file, with one JSON object on stdin --
`{"name": <run name>, "parameters": {...}}` -- and it prints **one** JSON value
on stdout.

What it does: it starts **two child processes** of this interpreter, each doing
the work `parameters["iters"]` asks for, and times both of them.

What it prints is the work, not the clock: `{"children": 2, "work": ..., "arm":
...}`. A wall-clock figure moves between two runs of the same candidate, and the
runner refuses a figure that moves ("a name-keyed answer and a script that is not
repeatable cannot be told apart"), so the compared value has to be one the work
determines. The measured seconds are written to stderr, where they are a record
of the run and not part of the answer: `measure` prints the JSON, the operator
reads the seconds.
"""
import json
import subprocess
import sys
import time

CHILD = (
    "import json, sys\n"
    "work = int(sys.argv[1])\n"
    "total = 0\n"
    "for index in range(work):\n"
    "    total = (total + index * 3) % 1000003\n"
    "print(json.dumps({'sum': total, 'work': work}))\n"
)


def main() -> int:
    try:
        request = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        print("the request is not JSON", file=sys.stderr)
        return 2
    if not isinstance(request, dict):
        print("the request is not an object", file=sys.stderr)
        return 2
    parameters = request.get("parameters")
    if not isinstance(parameters, dict):
        print("the request has no parameters", file=sys.stderr)
        return 2
    arm = parameters.get("arm")
    iters = parameters.get("iters")
    if not isinstance(arm, str) or not arm:
        print("the parameters name no arm", file=sys.stderr)
        return 2
    if isinstance(iters, bool) or not isinstance(iters, int) or iters < 1:
        print("the parameters name no positive work", file=sys.stderr)
        return 2
    total, work = 0.0, 0
    for _number in range(2):
        started = time.monotonic()
        run = subprocess.run([sys.executable, "-I", "-c", CHILD, str(iters)],
                             capture_output=True, text=True)
        total += time.monotonic() - started
        if run.returncode != 0:
            print("a child exited %d: %s" % (run.returncode, run.stderr[-200:]),
                  file=sys.stderr)
            return 1
        try:
            answer = json.loads(run.stdout)
        except ValueError:
            print("a child printed no JSON", file=sys.stderr)
            return 1
        work += int(answer["work"])
    print("two children, %.3f s together, arm %r" % (total, arm), file=sys.stderr)
    print(json.dumps({"arm": arm, "children": 2, "work": work}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
