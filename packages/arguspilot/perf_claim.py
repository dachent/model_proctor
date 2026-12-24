#!/usr/bin/env python3
"""perf_claim -- what a performance claim rests on, and the reader that refuses one.

A performance claim is a comparison, so it needs a **paired** measurement: one
`core.definitional` measurement whose candidates are the claim's two arms, a
result for each, a second attempt, and two results that differ. Anything less is
`perf_unpaired` -- the claim is refused, and the words say which part is missing,
because a number without its pair is a number nobody can check.

The measurement itself is `core/definitional.py`'s (`Definitional.measure`), run
once per candidate under two names with a cross-run; this module writes no second
runner. What it adds is the record and its reader:

* `claim(document)` -- read one claim and say whether it stands;
* the registered timing script (`tests/fixtures/perf/time_pair.py`): the wrapper
  times two child processes and prints **one** JSON value, so a candidate's
  result is one figure the runner can compare under another name.

Five ways a claim is refused, all `perf_unpaired`:

| what | why |
|---|---|
| no measurement | a claim with no measurement at all is a sentence |
| the arms are not the measurement's candidates, or there is one of them | one arm is not a pair |
| `attempt_no` below 2 | one attempt of a pair does not establish the pair |
| equal results | the two arms did not differ, so nothing was compared |
| `discriminating` is not `True` | the runner said its own answer follows the name |

A claim also names its measurement id and the script's sha256: a claim that
cannot be traced to the registered script is not a measurement record.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/perf_claim.py check --claim <claim.json>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import state_schema  # noqa: E402

# No live control: every answer of this reader rests on a stored measurement,
# and no seed can build a control.db with one. Its codes are pending rows.

SCHEMA = "bvh.perf.claim/1"
REFUSED = "perf_unpaired"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
#: What a claim must carry whatever it rests on. `measurement` is not here:
#: a claim with none is `perf_unpaired`, not a claim of the wrong shape.
FIELDS = ("claim_id", "statement", "arms")


class Refused(RuntimeError):
    """A call this module refuses instead of answering; `code` names the rule."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class Claim:
    """One claim read: whether it stands, and what it rests on when it does."""

    def __init__(self, ok: bool, detail: str, measurement_id: str = "",
                 results: dict = None):
        self.ok = ok
        self.code = "" if ok else REFUSED
        self.detail = detail
        self.measurement_id = measurement_id
        self.results = dict(results or {})

    def payload(self) -> dict:
        document = {"paired": self.ok, "measurement_id": self.measurement_id,
                    "results": self.results}
        if not self.ok:
            document["code"] = self.code
            document["detail"] = self.detail
        return document


def canonical(value) -> str:
    """One text for one result, so two results can be compared as they are."""
    return json.dumps(value, sort_keys=True, ensure_ascii=True, default=str)


def _unpaired(detail: str) -> Claim:
    return Claim(False, detail)


def claim(document, store=None) -> Claim:
    """Read one claim against the store it names; `perf_unpaired` when it fails."""
    if not isinstance(document, dict):
        raise Refused("claim_invalid", "the claim is not an object")
    for name in FIELDS:
        if name not in document:
            raise Refused("claim_invalid", "the claim has no %s" % name)
    if document.get("schema") not in (None, SCHEMA):
        raise Refused("claim_invalid", "the claim's schema is not %r" % SCHEMA)
    arms = document.get("arms")
    if not isinstance(arms, list) or len(arms) != 2 or not all(
            isinstance(one, str) and one.strip() for one in arms):
        raise Refused("claim_invalid",
                      "the claim's arms must be two names, not %r" % (arms,))
    if arms[0] == arms[1]:
        raise Refused("claim_invalid", "the claim names one arm twice")
    measurement = document.get("measurement")
    if measurement is None:
        return _unpaired("no measurement: a claim with none is a sentence")
    if not isinstance(measurement, dict):
        raise Refused("claim_invalid", "the measurement is not an object")
    if measurement.get("results") is not None and not isinstance(
            measurement["results"], dict):
        raise Refused("claim_invalid", "the measurement's results are not an object")
    measurement_id = measurement.get("measurement_id")
    if not isinstance(measurement_id, str) or not measurement_id.strip():
        return _unpaired("the measurement names no id")
    if not isinstance(store, (str, os.PathLike)) or not str(store).strip():
        return _unpaired("no store: a claim is a measurement the store holds, and "
                         "nothing else can confirm it")
    try:
        stored = _stored(store, measurement_id)
    except Refused as exc:
        return _unpaired("%s: %s" % (exc.code, exc.detail))
    if stored is None:
        return _unpaired("unknown measurement: the store holds no %r"
                         % measurement_id)

    script_sha = stored["script_sha256"]
    if measurement.get("script_sha256") not in (None, script_sha):
        return _unpaired("the claim names script %r, the store %r"
                         % (measurement.get("script_sha256"), script_sha))
    commit = measurement.get("script_commit")
    if not isinstance(commit, str) or not HEX40.match(commit):
        return _unpaired("the measurement names no script commit")
    if stored["refused_reason"]:
        return _unpaired("the stored measurement was refused: %s"
                         % stored["refused_reason"])
    if stored["discriminating"] != 1:
        return _unpaired("the runner did not call the stored measurement "
                         "discriminating (%r)" % (stored["discriminating"],))
    attempt = stored["attempt_no"]
    if not isinstance(attempt, int) or attempt < 2:
        return _unpaired("one attempt: the stored measurement is attempt %r, and a "
                         "claim rests on a repeated pair" % (attempt,))
    results = stored["results"]
    if not isinstance(results, dict):
        return _unpaired("the stored measurement holds no results")
    measured = sorted(results)
    if measured != sorted(arms):
        if len(measured) < 2:
            return _unpaired(
                "one candidate: the measurement holds %s, a pair needs %s"
                % (measured, sorted(arms)))
        return _unpaired("the measurement's candidates %s are not the claim's "
                         "arms %s" % (measured, sorted(arms)))
    # the results are compared as the script gave them: no arm name, no input in
    # them, so an equal pair shows a script that did not measure a difference
    if canonical(results[arms[0]]) == canonical(results[arms[1]]):
        return _unpaired("equal results: %s and %s both gave %s"
                         % (arms[0], arms[1], canonical(results[arms[0]])))
    seconds = {}
    for arm in arms:
        one = results[arm]
        value = one.get("seconds") if isinstance(one, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return _unpaired("no measured time for %s: the claim is about the "
                             "clock, and the result carries %r" % (arm, one))
        seconds[arm] = value
    if seconds[arms[0]] == seconds[arms[1]]:
        return _unpaired("equal seconds: %s and %s both took %r"
                         % (arms[0], arms[1], seconds[arms[0]]))
    return Claim(True, "paired over attempt %d: %s %r s, %s %r s"
                 % (attempt, arms[0], seconds[arms[0]], arms[1],
                    seconds[arms[1]]), measurement_id, results)


def _stored(store, measurement_id):
    """The store's own row for this measurement, or None when it holds none."""
    try:
        conn = state_schema.open_control(Path(store))
    except state_schema.SchemaRefused as exc:
        raise Refused(exc.code, exc.detail or exc.path or "") from None
    try:
        row = conn.execute(
            "SELECT attempt_no, script_sha256, results, discriminating, "
            "refused_reason FROM measurements WHERE id=?",
            (measurement_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    out = dict(row)
    try:
        out["results"] = json.loads(out["results"]) if out["results"] else None
    except (TypeError, ValueError):
        raise Refused("store_unreadable",
                      "the store's results for %r are not JSON" % measurement_id)
    return out


def script_digest(path) -> str:
    """The sha256 a ruling registers for its timing script: its text, not its bytes."""
    data = Path(path).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("check", help="read one claim")
    one.add_argument("--claim", required=True)
    one.add_argument("--store", required=True,
                     help="the control.db whose measurements the claim is about")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        try:
            document = json.loads(Path(args.claim).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise Refused("claim_invalid",
                          "%s: %s" % (args.claim, type(exc).__name__)) from None
        answer = claim(document, store=args.store)
    except Refused as exc:
        print(json.dumps({"refused": exc.code, "code": exc.code,
                          "detail": exc.detail}, indent=2))
        return 2
    print(json.dumps(answer.payload(), indent=2, sort_keys=True))
    return 0 if answer.ok else 1


if __name__ == "__main__":
    sys.exit(main())
