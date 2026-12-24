#!/usr/bin/env python3
"""time_pair -- the registered timing script of a performance claim.

It is started by `core/definitional.py`'s measurement runner: `-I`, in an empty
working folder that holds only this file, with one JSON object on stdin --
`{"name": <run name>, "parameters": {...}}` -- and it prints **one** JSON value
on stdout.

What it does: it starts **two child processes** of this interpreter, each doing
the work `parameters["iters"]` asks for, and times both. It does that three times
and reports the median round, in whole seconds, so the answer a runner compares
twice is the clock it measured and not the parameter it was handed: the value
carries no arm name and no input, and two arms given the same work give the same
answer — the runner's own rule then refuses the pair, and the claim falls with it.
"""
import json
import statistics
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

ROUNDS = 3


def one_round(iters):
    """Two children, each doing `iters` steps; the round's whole seconds."""
    started = time.monotonic()
    for _number in range(2):
        run = subprocess.run([sys.executable, "-I", "-c", CHILD, str(iters)],
                             capture_output=True, text=True)
        if run.returncode != 0:
            raise RuntimeError("a child exited %d: %s"
                               % (run.returncode, run.stderr[-200:]))
        answer = json.loads(run.stdout)
        if int(answer.get("work") or 0) != iters:
            raise RuntimeError("a child did not do the work: %r" % (answer,))
    return int(round(time.monotonic() - started, 0))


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
    iters = parameters.get("iters")
    if isinstance(iters, bool) or not isinstance(iters, int) or iters < 1:
        print("the parameters name no positive work", file=sys.stderr)
        return 2
    try:
        rounds = [one_round(iters) for _number in range(ROUNDS)]
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    seconds = int(statistics.median(rounds))
    print("rounds %r, median %d s" % (rounds, seconds), file=sys.stderr)
    print(json.dumps({"children": 2, "seconds": seconds}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
