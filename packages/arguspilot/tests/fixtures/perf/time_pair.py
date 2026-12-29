"""time_pair -- the registered script of a performance claim: work counted.

It is started by `core/definitional.py`'s measurement runner: `-I`, in an empty
working folder that holds only this file, with one JSON object on stdin --
`{"name": <run name>, "parameters": {...}}` -- and it prints **one** JSON value
on stdout.

What it does: it starts **two child processes** of this interpreter, each doing
the work `parameters["iters"]` asks for, and times both.

What it prints is the **work it did and the digest of what the children wrote** --
two things that repeat exactly, which is what the runner's own rule needs (it
compares a candidate's answer twice and refuses one that moves). The clock is
measured and written to stderr as the attempt's note: the claim this script
supports is *work counted*, with the seconds beside it, never a claim about a
clock the runner cannot take. See `docs/steps/S10-C.md`.
"""
import hashlib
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
    """Two children, each doing `iters` steps; the round's seconds and its bytes."""
    started = time.monotonic()
    output = b""
    for _number in range(2):
        run = subprocess.run([sys.executable, "-I", "-c", CHILD, str(iters)],
                             capture_output=True)
        if run.returncode != 0:
            raise RuntimeError("a child exited %d: %s"
                               % (run.returncode,
                                  run.stderr[-200:].decode("utf-8", "replace")))
        answer = json.loads(run.stdout.decode("utf-8"))
        if int(answer.get("work") or 0) != iters:
            raise RuntimeError("a child did not do the work: %r" % (answer,))
        output += run.stdout
    return time.monotonic() - started, output


def work(iters):
    """Every round's seconds, and the bytes the children wrote."""
    rounds, output = [], b""
    for _number in range(ROUNDS):
        seconds, written = one_round(iters)
        rounds.append(seconds)
        output += written
    return [round(one, 3) for one in rounds], output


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
        rounds, output = work(iters)
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    seconds = round(statistics.median(rounds), 3)
    print("rounds %r, median %.3f s -- a note, not the answer" % (rounds, seconds),
          file=sys.stderr)
    print(json.dumps({"output_sha256": hashlib.sha256(output).hexdigest(),
                      "steps": 2 * iters}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
