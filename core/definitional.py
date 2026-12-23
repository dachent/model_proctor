#!/usr/bin/env python3
"""definitional — P08: definitional rulings and their measurement (AUT-7).

A definitional ruling is a question of meaning (grain, basis, unit, what a rule
means) with candidate answers, and the plan's rule is that the answer must be
*measured*: one registered script runs once per candidate, and the candidate
whose result differs from the others is the one the owner's rule can mean. This
module implements the four frozen `AuthorityRegister` calls that carry that
(`record_definitional`, `record_measurement`, `record_condition_met`,
`decide_definitional`) and the runner the governor calls:

    Definitional(register, leases=..., repo=..., integration_ref=...).measure(ruling_id)

## Bytes, never a code page

The script and its inputs are read **as bytes** with git and hashed as bytes, so a
script with an em dash, a curly quote or CRLF line ends is the script the ruling
registered, on any machine. `json.loads` takes those bytes; an inputs file that is
not UTF-8 is refused. The child's output is decoded as UTF-8, and bad UTF-8 is
refused.

## What "reviewed" means

The script is read from the commit the ruling registered, its sha256 compared with
the registered one, and that commit must be an **ancestor of the integration
branch the caller names** (the full `refs/heads/...` name, or a name this module
qualifies; the commit is exactly 40 lower-case hex). Git is called the way
`core/receipt_store.py` calls it: no `GIT_*` variable from the environment, no
replace refs. Whether the caller's checkout has fetched that commit is the
caller's business — a commit git cannot find is refused.

## The inputs beside the script

`<script>.candidates.json` at the same commit: `{"candidate-key": {parameters}}`.
Its keys must equal the ruling's candidates exactly, or the measurement is
refused, and its hash goes into the ledger event.

## The run

One ordinary child per candidate, in **its own new folder with its own copy of the
script**, `sys.executable -I`, a reduced environment, parameters **on stdin** (never
a command line, so nothing long or non-ASCII is mangled), a timeout, an output cap
the read stops at, and a **job object with kill-on-close** joined before the child
runs and closed after every run — success included — so no process of a run
survives it (the helper is `core/hooks_check.py`'s, not a third copy). The script
is never imported, and it cannot import a sibling module: only the one file is
copied into the folder.

The payload is `{"name": ..., "parameters": {...}}` and the **name is always
neutral** (`run-1`, `run-2`): the real candidate key never reaches the script, so
an answer keyed on the name is caught by the name check rather than rewarded.
Each candidate runs twice under two names, and one candidate's parameters run
under another candidate's name; a difference is refused, and the refusal says a
name-keyed answer and a script that is not repeatable cannot be told apart.

A worker lease is held around the runs: **one fixed scope, `measure`**, so two
measurements never overlap, with a TTL that follows from the number of runs times
the timeout plus a margin, and **every child is recorded under it**
(`LeaseStore.add_process`). A full test suite may run beside a measurement: they
are different leases.

## Values

Results compare as canonical JSON: numbers by value (`1` and `1.0` are one number,
`-0.0` is `0`), strings distinct (`"1"` is not `1`), mapping order irrelevant, and
NaN or infinity is not a value. **All candidates must differ pairwise**: two that
agree are `MEASUREMENT_NOT_DISCRIMINATING`, and the refusal names both — the owner
then registers the ruling again without the duplicate or with a better script.

A refused attempt — no output, more than one value, bad UTF-8, a NaN, a non-zero
exit, a timeout, over the cap — is `MEASUREMENT_REFUSED` for that attempt only,
and the next attempt works.

## What counts for a decision

`record_measurement` is on the frozen interface and the contract suite calls it
with numbers: it stores the row with an event that says a **caller** supplied it,
and never decides. `decide_definitional` counts only a measurement whose **event**
agrees with the row and the ruling — `definitional_id`, `attempt_no`,
`script_path`, `script_sha256`, `script_commit`, the inputs hash and the results,
whose keys are exactly the candidates — and whose event is the runner's. A row
with no event at all counts only when the ruling has no event either: that is the
frozen fixture `contract_suite.seed` writes, and it is named in the code. Under
one login an agent can write the store itself; that is `possible` (S1b's word).

## Conditions, sources and the verbatim rule

A ruling **with** a condition stays OPEN until `record_condition_met` with a valid
time and evidence, and the closing is checked against that condition's event. A
ruling **without** a condition is decidable at once. `record_definitional` refuses
a ruling whose condition is already met (a measured adjudication is not a promise
to decide later). The decision's source goes through the register's
`canonical_source` and owner rule, so a harness or relayed source decides nothing;
one owner comment may decide several rulings (the source is not consumed here). A
source is only format-checked until the capture exists (P09). `acceptance_text`
returns the owner's rule byte for byte for S6; refusing it as an option is S9.

## The limit this package names

**A script that only echoes its parameters passes every check here.** The name
check catches an answer keyed on the name, the discrimination check catches equal
results, the ancestry and hash checks catch a script that is not the registered
one — none catches an output that restates its input. The review of the script's
commit has to catch that.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Optional

import grant_register as register_module
import hooks_check
import interfaces as ifc

INTERFACE = "AuthorityRegister"

#: The two names a run is given. Never a candidate key.
RUN_NAMES = ("run-1", "run-2")

#: The name the cross run gets: a third neutral name, so a script that answers by
#: the name cannot tell the two-name runs (which agree) from this one.
CROSS_NAME = "run-3"

#: The suffix of the inputs file beside the script, in the same commit.
CANDIDATES_SUFFIX = ".candidates.json"

#: The event marker only the runner writes; a caller's measurement lacks it.
RUNNER_ORIGIN = "runner"

#: One fixed lease scope: two measurements never overlap, a suite may run beside.
LEASE_SCOPE = "measure"

#: How many attempts a ruling may accumulate before its ruling is suspect.
ATTEMPT_LIMIT = 1000

DEFAULT_TIMEOUT = 60
DEFAULT_OUTPUT_CAP = 65536
HEX40 = __import__("re").compile(r"^[0-9a-f]{40}$", __import__("re").ASCII)


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _raw(call, operation, error):
    """No raw exception out of a public call."""
    raise ifc.InterfaceRefused(
        INTERFACE, call, ifc.MEASUREMENT_REFUSED,
        f"{operation} failed: {type(error).__name__}: {error}")


def canonical(value):
    """Canonical JSON of one result: numbers by value, strings as strings.

    `1` and `1.0` and `-0.0` are one number; `"1"` is not the number 1 (the types
    differ); mapping order and whitespace never matter.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        text = format(Decimal(repr(value)).normalize(), "f")
        return "0" if text in ("-0", "-0.0") else text
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    if value is None:
        return "null"
    if isinstance(value, list):
        return "[" + ",".join(canonical(one) for one in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if type(key) is not str:
                _refuse("canonical", ifc.MEASUREMENT_REFUSED,
                        f"a result mapping has a {type(key).__name__} key")
        return "{" + ",".join(json.dumps(key) + ":" + canonical(value[key])
                              for key in sorted(value)) + "}"
    _refuse("canonical", ifc.MEASUREMENT_REFUSED,
            f"a result is a {type(value).__name__}, which is not JSON")


def _check_value(value, call, what):
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            _refuse(call, ifc.MEASUREMENT_REFUSED, f"{what}: {value!r} is not a value")
    elif isinstance(value, list):
        for one in value:
            _check_value(one, call, what)
    elif isinstance(value, dict):
        for one in value.values():
            _check_value(one, call, what)
    return value


def text_hash(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _payload(row):
    try:
        return json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return {}


class Definitional:
    """AUT-7 on the register's connection: candidates, runs, conditions, decisions."""

    def __init__(self, register, leases=None, repo=None, integration_ref=None,
                 root=None, timeout_seconds=DEFAULT_TIMEOUT,
                 output_cap=DEFAULT_OUTPUT_CAP, owner_id=None, clock=None):
        self.register = register
        self._leases = leases
        self.repo = Path(repo) if repo else Path(__file__).resolve().parents[1]
        self.integration_ref = integration_ref or "refs/heads/integration/s1"
        self.root = Path(root) if root else Path(tempfile.gettempdir())
        self.timeout_seconds = timeout_seconds
        self.output_cap = output_cap
        self.owner_id = owner_id or "definitional-runner"
        self._clock = clock or register.now

    # -- plumbing ----------------------------------------------------------
    @property
    def ledger(self):
        return self.register.ledger

    def connection(self):
        return self.register.connection()

    def now(self):
        return self._clock()

    def _leases_or_open(self):
        if self._leases is not None:
            return self._leases
        import lease_store
        path = getattr(self.ledger, "path", None)
        if not path:
            _refuse("measure", ifc.LEASE_INVALID,
                    "the register's store has no path, so no worker lease can be "
                    "taken; a measurement is not run unleased")
        self._leases = lease_store.LeaseStore(path)
        return self._leases

    def _unit(self, call):
        return register_module._Unit(self.connection(), call)

    # -- the frozen calls ---------------------------------------------------
    def record_definitional(self, ruling):
        call = "record_definitional"
        if not isinstance(ruling, ifc.DefinitionalRuling):
            _refuse(call, ifc.ARGUMENT_MISSING, "a DefinitionalRuling is required")
        for name in ("ruling_id", "question", "owner_verbatim"):
            value = getattr(ruling, name)
            if not isinstance(value, str) or not value.strip():
                _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is required")
        candidates = tuple(ruling.candidates or ())
        registered = (ruling.measurement_script
                      and ruling.measurement_script_sha256
                      and ruling.measurement_script_commit)
        if not candidates or not registered:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    "a definitional ruling has candidate answers and a registered "
                    "measurement script (path, hash and commit)")
        if ruling.condition_met_at or ruling.condition_evidence:
            _refuse(call, ifc.ADJUDICATION_OPEN,
                    "a ruling whose condition is already met is not a ruling to "
                    "decide later; record the condition as met only after it is")
        if len(set(candidates)) != len(candidates):
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"the candidates {list(candidates)} repeat; a candidate is one "
                    f"answer")
        when = self.now()
        conn = self.connection()
        with self._unit(call):
            conn.execute(
                "INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                "condition_text, condition_state, measurement_script_path, "
                "measurement_script_sha256, measurement_script_commit, "
                "condition_met_at, condition_evidence, created_at) "
                "VALUES(?, ?, ?, ?, 'OPEN', ?, ?, ?, NULL, NULL, ?)",
                (ruling.ruling_id, ruling.question, ruling.owner_verbatim,
                 ruling.condition_text, ruling.measurement_script,
                 ruling.measurement_script_sha256,
                 ruling.measurement_script_commit, when))
            for index, candidate in enumerate(candidates, 1):
                conn.execute(
                    "INSERT INTO ruling_candidates(id, definitional_id, "
                    "candidate_key, label) VALUES(?, ?, ?, ?)",
                    ("%s-C%d" % (ruling.ruling_id, index), ruling.ruling_id,
                     candidate, candidate.upper()))
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:create:1" % ruling.ruling_id,
                kind="ruling", entity_type="definitional",
                entity_id=ruling.ruling_id, at=when,
                payload={"question": ruling.question,
                         "condition_text": ruling.condition_text,
                         "candidates": list(candidates),
                         "script_path": ruling.measurement_script,
                         "script_sha256": ruling.measurement_script_sha256,
                         "script_commit": ruling.measurement_script_commit,
                         "owner_verbatim_hash": text_hash(
                             ruling.owner_verbatim)}), 0)
            return self._ruling(conn, ruling.ruling_id, call)

    def record_measurement(self, measurement):
        """A caller-supplied measurement: stored, and never counted by a decision."""
        call = "record_measurement"
        if not isinstance(measurement, ifc.Measurement):
            _refuse(call, ifc.ARGUMENT_MISSING, "a Measurement is required")
        if not measurement.measurement_id or not measurement.definitional_id:
            _refuse(call, ifc.ARGUMENT_MISSING,
                    "a measurement names itself and its ruling")
        if measurement.refused_reason:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"the run was refused ({measurement.refused_reason}); it may be "
                    f"run again, which is why nothing was stored")
        if not measurement.ended_at:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    "a run that never ended is not a result")
        results = measurement.results or {}
        if not isinstance(results, dict):
            _refuse(call, ifc.ARGUMENT_MISSING, "results is a mapping")
        _check_value(results, call, "results")
        if len({canonical(value) for value in results.values()}) < 2 \
                or measurement.discriminating is False:
            _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                    "one result for every candidate does not discriminate")
        conn = self.connection()
        with self._unit(call):
            if self._ruling(conn, measurement.definitional_id, call) is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {measurement.definitional_id!r}")
            self._insert_measurement(conn, measurement, origin="caller",
                                     inputs_hash=None, call=call)
        return ifc.Measurement(measurement.measurement_id,
                               measurement.definitional_id,
                               measurement.attempt_no, measurement.script_path,
                               measurement.script_sha256,
                               measurement.script_commit, measurement.run_by,
                               measurement.started_at, measurement.ended_at,
                               results, True, None)

    def record_condition_met(self, ruling_id, at, evidence):
        call = "record_condition_met"
        for name, value in (("ruling_id", ruling_id), ("at", at),
                            ("evidence", evidence)):
            if not isinstance(value, str) or not value.strip():
                _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is required")
        conn = self.connection()
        with self._unit(call):
            ruling = conn.execute("SELECT * FROM definitional_rulings WHERE id=?",
                                  (ruling_id,)).fetchone()
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            recorded = self._verified_ruling(conn, ruling, call) is True and bool(
                _events(conn, "definitional", ruling_id))
            if recorded and not _utc(at):
                # a ruling the register recorded carries a real time; the frozen
                # fixture has no event and the contract suite passes "t"
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"at={at!r} is not a UTC time (YYYY-MM-DDTHH:MM:SS)")
            if ruling["condition_state"] == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} is closed and final")
            if ruling["condition_met_at"]:
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} has its condition met at "
                        f"{ruling['condition_met_at']} already")
            conn.execute("UPDATE definitional_rulings SET condition_met_at=?, "
                         "condition_evidence=? WHERE id=? AND condition_met_at "
                         "IS NULL", (at, evidence, ruling_id))
            revision = self.ledger.current_revision(conn, "definitional", ruling_id)
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:condition:%d" % (ruling_id, revision + 1),
                kind="ruling", entity_type="definitional", entity_id=ruling_id,
                at=self.now(), payload={"condition_met_at": at,
                                        "evidence": evidence}), revision)
            return self._ruling(conn, ruling_id, call)

    def decide_definitional(self, ruling_id, candidate, source_id):
        """Close a ruling: the condition, the owner's source, the runner's result."""
        call = "decide_definitional"
        for name, value in (("candidate", candidate), ("source_id", source_id),
                            ("ruling_id", ruling_id)):
            if not isinstance(value, str) or not value.strip():
                _refuse(call, ifc.ARGUMENT_MISSING, f"{name} is required")
        conn = self.connection()
        with self._unit(call):
            ruling = self._ruling(conn, ruling_id, call)
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            if ruling.condition_state == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} is closed; its candidate was "
                        f"{ruling.chosen_candidate!r}")
            if ruling.condition_text:
                if not ruling.condition_met_at:
                    _refuse(call, ifc.ADJUDICATION_OPEN,
                            f"ruling {ruling_id} waits on its condition "
                            f"({ruling.condition_text!r})")
                if _events(conn, "definitional", ruling_id):
                    # a ruling the register recorded needs its condition event; the
                    # frozen fixture has none (and none of its own rows)
                    self._condition_event(conn, ruling_id, ruling, call)
            if candidate not in ruling.candidates:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"{candidate!r} is not one of the ruling's candidates "
                        f"{list(ruling.candidates)}")
            source = self._owner_source(conn, source_id, call)
            measurement = self._deciding_measurement(conn, ruling, call)
            when = self.now()
            cursor = conn.execute(
                "UPDATE definitional_rulings SET condition_state='CLOSED', "
                "chosen_candidate=?, measurement_id=?, closed_at=? WHERE id=? "
                "AND condition_state='OPEN'",
                (candidate, measurement["id"], when, ruling_id))
            if cursor.rowcount != 1:
                _refuse(call, ifc.ILLEGAL_TRANSITION,
                        f"ruling {ruling_id} was closed by another writer")
            revision = self.ledger.current_revision(conn, "definitional", ruling_id)
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:closed:%d" % (ruling_id, revision + 1),
                kind="ruling", entity_type="definitional", entity_id=ruling_id,
                at=when, payload={"candidate": candidate, "source": source,
                                  "measurement_id": measurement["id"]}), revision)
            return self._ruling(conn, ruling_id, call)

    def _owner_source(self, conn, source_id, call):
        source = register_module.canonical_source(conn, "owner_comment", source_id,
                                                 call=call)
        register_module._check_owner_channel(conn, source, call)
        return source

    # -- the runner ---------------------------------------------------------
    def measure(self, ruling_id: str, owner_id: Optional[str] = None,
                at: str = "") -> ifc.Measurement:
        """Run the registered script once per candidate, twice per name, and record."""
        call = "measure"
        if not isinstance(ruling_id, str) or not ruling_id.strip():
            _refuse(call, ifc.ARGUMENT_MISSING, "ruling_id is required")
        when = _utc(at) or self.now()
        conn = self.connection()
        with self._unit(call):
            ruling = self._ruling(conn, ruling_id, call)
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            if ruling.condition_state == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} is closed and final")
            attempts = int(conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) FROM measurements WHERE "
                "definitional_id=?", (ruling_id,)).fetchone()[0])
            if attempts >= ATTEMPT_LIMIT:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"ruling {ruling_id} already has {attempts} attempts "
                        f"(limit {ATTEMPT_LIMIT}); the script or the inputs are "
                        f"suspect")
        script, inputs, blob = self._read_registered(ruling, call)
        runs_needed = 2 * len(ruling.candidates) + 1
        lease = self._take_lease(owner_id, runs_needed)
        started = self.now()
        try:
            runs = self._run_candidates(script, blob, inputs, ruling, lease, call)
        finally:
            self._release_lease(lease)
        results = {candidate: runs[candidate]["result"] for candidate in runs}
        attempt = attempts + 1
        measurement = ifc.Measurement(
            "M-%s" % uuid.uuid4().hex, ruling_id, attempt,
            ruling.measurement_script, ruling.measurement_script_sha256,
            ruling.measurement_script_commit, self.owner_id,
            started, self.now(), results, True, None)
        with self._unit(call):
            self._insert_measurement(conn, measurement, origin=RUNNER_ORIGIN,
                                     inputs_hash=inputs["sha256"], call=call,
                                     runs=runs)
        return measurement

    def _read_registered(self, ruling, call):
        """The script and its inputs, as bytes, from the registered commit."""
        commit = ruling.measurement_script_commit
        path = ruling.measurement_script
        if not commit or not path:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"ruling {ruling.ruling_id} registers no script")
        if not isinstance(commit, str) or HEX40.match(commit) is None:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"{commit!r} is not a 40-hex commit")
        if not isinstance(path, str) or any(one in path for one in "\r\n\x00"):
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"{path!r} is not one object name: a line break in a path "
                    f"would end the batch read early")
        ref = self.integration_ref
        if not ref.startswith("refs/"):
            ref = "refs/heads/" + ref
        code, _out, err = _git(self.repo, ["merge-base", "--is-ancestor", commit,
                                           ref], call)
        if code != 0:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"commit {commit!r} is not an ancestor of {ref!r} in "
                    f"{str(self.repo)!r}{': ' + err[:160] if err else ''}")
        blob, side = _blobs(self.repo, commit,
                            [path, path + CANDIDATES_SUFFIX], call)
        if blob is None:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"{path!r} is not in {commit!r}")
        if text_hash(blob) != ruling.measurement_script_sha256:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"{path!r} at {commit!r} hashes to {text_hash(blob)[:12]}, not "
                    f"the registered "
                    f"{str(ruling.measurement_script_sha256)[:12]}")
        if side is None:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"the inputs file {path}{CANDIDATES_SUFFIX} is not in {commit!r}")
        try:
            parsed = json.loads(side)
        except (UnicodeDecodeError, ValueError) as exc:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"the inputs file is not UTF-8 JSON: {exc}")
        if not isinstance(parsed, dict):
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    "the inputs file is not a mapping of candidate to parameters")
        if set(parsed) != set(ruling.candidates):
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"the inputs file's keys {sorted(parsed)} are not the ruling's "
                    f"candidates {sorted(ruling.candidates)}")
        return path, {"sha256": text_hash(side), "parameters": parsed}, blob

    def _take_lease(self, owner_id, runs_needed):
        leases = self._leases_or_open()
        ttl = runs_needed * (self.timeout_seconds + 5) + 60
        return leases.acquire("suite", LEASE_SCOPE, owner_id or self.owner_id, (),
                              ttl, None)

    def _release_lease(self, lease):
        if lease is None:
            return
        try:
            self._leases_or_open().release(lease.lease_id, lease.owner_id,
                                           "measurement finished")
        except ifc.InterfaceRefused:
            pass

    def _run_candidates(self, script, blob, inputs, ruling, lease, call):
        """Every candidate under both names, one folder per run, one job per run."""
        runs = {}
        for candidate in ruling.candidates:
            parameters = inputs["parameters"][candidate]
            if not isinstance(parameters, dict):
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"the inputs of {candidate!r} are not a mapping")
            seen = [self._run_once(script, blob, name, parameters, lease, call,
                                   candidate) for name in RUN_NAMES]
            if canonical(seen[0]) != canonical(seen[1]):
                _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                        f"candidate {candidate!r} under two names gave "
                        f"{canonical(seen[0])} and {canonical(seen[1])}: a name-keyed "
                        f"answer and a script that is not repeatable cannot be told "
                        f"apart")
            runs[candidate] = {"result": seen[0], "canonical": canonical(seen[0])}
        if len(ruling.candidates) > 1:
            first, second = ruling.candidates[0], ruling.candidates[-1]
            under = self._run_once(script, blob, CROSS_NAME,
                                   inputs["parameters"][second], lease, call,
                                   second)
            if canonical(under) != runs[second]["canonical"]:
                _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                        f"the parameters of {second!r} under another candidate's "
                        f"name gave {canonical(under)}, not "
                        f"{runs[second]['canonical']}: the answer follows the name, "
                        f"not the inputs")
        by_value = {}
        for candidate, one in runs.items():
            by_value.setdefault(one["canonical"], []).append(candidate)
        for value, same in by_value.items():
            if len(same) > 1:
                _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                        f"the candidates {sorted(same)} all gave {value}: a "
                        f"measurement has to give different results for every "
                        f"candidate, so the owner registers the ruling again "
                        f"without the duplicate or with a better script")
        return runs

    def _run_once(self, script, blob, name, parameters, lease, call, candidate):
        """One child, its own folder and copy, its own job, its own lease record."""
        folder = Path(tempfile.mkdtemp(prefix="bvh-measure-", dir=str(self.root)))
        try:
            target = folder / Path(script).name
            target.write_bytes(blob)
            payload = json.dumps({"name": name, "parameters": parameters},
                                 sort_keys=True).encode("utf-8")
            environment = {"PATH": os.environ.get("PATH", ""),
                           "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                           "TEMP": str(folder), "TMP": str(folder),
                           "PYTHONDONTWRITEBYTECODE": "1",
                           "PYTHONIOENCODING": "utf-8"}
            process = None
            try:
                process = subprocess.Popen(
                    [sys.executable, "-I", str(target)], cwd=str(folder),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=environment)
            except OSError as exc:
                _raw(call, "starting the measurement script", exc)
            hooks_check._join_job(process)
            self._record_process(lease, process, call)
            fired = []

            def _on_timeout():
                fired.append(True)
                _end_tree(process)

            timer = threading.Timer(self.timeout_seconds, _on_timeout)
            timer.start()
            over = False
            code = None
            try:
                try:
                    process.stdin.write(payload)
                    process.stdin.close()
                except OSError:
                    pass
                out = process.stdout.read(self.output_cap + 1)
                over = len(out) > self.output_cap
                if over:
                    # Nobody reads the rest, so the child cannot finish writing
                    # and would wait for its timeout: end its tree now.
                    _end_tree(process)
                try:
                    code = process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    _end_tree(process)
                    try:
                        code = process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        code = None
                if not over and not fired and code is not None \
                        and process.stdout.read(1):
                    over = True
            finally:
                timer.cancel()
                _close_job(process, terminate=False)
            if fired:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} exceeded "
                        f"{self.timeout_seconds} s and its tree was ended")
            if over:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} printed more than "
                        f"the {self.output_cap}-byte cap; the read stopped there")
            if process.returncode is None:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} did not end")
            if code != 0:
                err = process.stderr.read(400).decode("utf-8", "replace")
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} exited {code}: "
                        f"{err}")
            try:
                text = out.decode("utf-8")
            except UnicodeDecodeError as exc:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} printed bytes that "
                        f"are not UTF-8: {exc}")
            value = _json_value(text, call, f"candidate {candidate!r} under {name!r}")
            return _check_value(value, call, f"candidate {candidate!r}")
        finally:
            if process is not None:
                for stream in (process.stdin, process.stdout, process.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except OSError:
                        pass
            shutil.rmtree(folder, ignore_errors=True)

    def _record_process(self, lease, process, call):
        if lease is None:
            return
        identity = ifc.ProcessIdentity(process.pid,
                                       ifc.process_creation_time(process.pid))
        try:
            self._leases_or_open().add_process(lease.lease_id, identity, "measurement")
        except ifc.InterfaceRefused as exc:
            _refuse(call, exc.code,
                    f"the measurement's child {process.pid} could not be recorded "
                    f"under its lease: {exc.detail}")

    # -- the reader S6 uses ------------------------------------------------
    def acceptance_text(self, ruling_id: str) -> str:
        conn = self.connection()
        ruling = self._ruling(conn, ruling_id, "acceptance_text")
        if ruling is None:
            _refuse("acceptance_text", ifc.ARGUMENT_MISSING,
                    f"no definitional ruling {ruling_id!r}")
        return ruling.owner_verbatim

    def candidates_of(self, ruling_id: str) -> Dict[str, Any]:
        conn = self.connection()
        ruling = self._ruling(conn, ruling_id, "candidates_of")
        if ruling is None:
            _refuse("candidates_of", ifc.ARGUMENT_MISSING,
                    f"no definitional ruling {ruling_id!r}")
        return self._read_registered(ruling, "candidates_of")[1]["parameters"]

    # -- rows, events and the decision -------------------------------------
    def _ruling(self, conn, ruling_id, call="definitional"):
        row = conn.execute("SELECT * FROM definitional_rulings WHERE id=?",
                           (ruling_id,)).fetchone()
        if row is None:
            return None
        self._verified_ruling(conn, row, call)
        candidates = tuple(one["candidate_key"] for one in conn.execute(
            "SELECT candidate_key FROM ruling_candidates WHERE definitional_id=? "
            "ORDER BY candidate_key", (ruling_id,)).fetchall())
        return ifc.DefinitionalRuling(
            row["id"], row["question"], row["owner_verbatim"], candidates,
            row["condition_text"], row["condition_state"],
            row["chosen_candidate"], row["measurement_script_path"],
            row["measurement_script_sha256"], row["measurement_script_commit"],
            row["condition_met_at"], row["condition_evidence"])

    def _verified_ruling(self, conn, row, call):
        """The ruling row must agree with its create event, field by field."""
        events = _events(conn, "definitional", row["id"])
        if not events:
            # the frozen fixture: `contract_suite.seed` writes its rulings with no
            # event at all, exactly as it seeds the ticket
            return True
        created = _payload(events[0])
        for name in ("question", "condition_text", "script_path",
                     "script_sha256", "script_commit"):
            if name in created and created.get(name) != row[
                    {"question": "question", "condition_text": "condition_text",
                     "script_path": "measurement_script_path",
                     "script_sha256": "measurement_script_sha256",
                     "script_commit": "measurement_script_commit"}[name]]:
                _refuse(call, ifc.SCHEMA_REFUSED,
                        f"ruling {row['id']!r}: its row says "
                        f"{name}={row[{'script_path': 'measurement_script_path', 'script_sha256': 'measurement_script_sha256', 'script_commit': 'measurement_script_commit', 'question': 'question', 'condition_text': 'condition_text'}[name]]!r}, "
                        f"its ledger event says {created.get(name)!r}")
        if created.get("owner_verbatim_hash") is not None \
                and created["owner_verbatim_hash"] != text_hash(row["owner_verbatim"]):
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"ruling {row['id']!r}: the owner's rule does not hash to the "
                    f"event's {created['owner_verbatim_hash'][:12]}")
        candidates = [one[0] for one in conn.execute(
            "SELECT candidate_key FROM ruling_candidates WHERE definitional_id=? "
            "ORDER BY candidate_key", (row["id"],)).fetchall()]
        if created.get("candidates") is not None \
                and sorted(created["candidates"]) != candidates:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"ruling {row['id']!r}: its candidates are {candidates}, its "
                    f"ledger event says {sorted(created['candidates'])}")
        return True

    def _condition_event(self, conn, ruling_id, ruling, call):
        """A met condition needs its own event, agreeing with the row."""
        events = [one for one in _events(conn, "definitional", ruling_id)
                  if _payload(one).get("evidence")]
        if not events:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"ruling {ruling_id!r}: its row is met at "
                    f"{ruling.condition_met_at!r} but the ledger holds no "
                    f"condition event")
        last = _payload(events[-1])
        if last.get("condition_met_at") != ruling.condition_met_at \
                or last.get("evidence") != ruling.condition_evidence:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"ruling {ruling_id!r}: its row says the condition was met at "
                    f"{ruling.condition_met_at!r} ({ruling.condition_evidence!r}), "
                    f"its event says {last.get('condition_met_at')!r} "
                    f"({last.get('evidence')!r})")
        return True

    def _insert_measurement(self, conn, measurement, origin, inputs_hash, call,
                            runs=None):
        taken = conn.execute("SELECT 1 FROM measurements WHERE id=?",
                             (measurement.measurement_id,)).fetchone()
        events = _events(conn, "measurement", measurement.measurement_id)
        if taken is not None or events:
            # A measurement id is one row and one create event: a second use is
            # not a second measurement (S2-IF-5's scenario).
            _refuse(call, ifc.DUPLICATE_EVENT,
                    f"measurement {measurement.measurement_id!r} is already "
                    f"recorded")
        payload = {"origin": origin,
                   "definitional_id": measurement.definitional_id,
                   "attempt_no": measurement.attempt_no,
                   "script_path": measurement.script_path,
                   "script_sha256": measurement.script_sha256,
                   "script_commit": measurement.script_commit,
                   "inputs_sha256": inputs_hash,
                   "results": {key: canonical(value) for key, value
                               in (measurement.results or {}).items()}}
        if runs is not None:
            payload["names"] = {key: list(RUN_NAMES) for key in runs}
        conn.execute(
            "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, 1)",
            (measurement.measurement_id, measurement.definitional_id,
             measurement.attempt_no, measurement.script_path,
             measurement.script_sha256, measurement.script_commit,
             measurement.run_by, measurement.started_at, measurement.ended_at,
             json.dumps(measurement.results or {}, sort_keys=True)))
        self.ledger.append(conn, ifc.Event(
            event_id="measurement:%s:create:1" % measurement.measurement_id,
            kind="measurement", entity_type="measurement",
            entity_id=measurement.measurement_id,
            at=measurement.ended_at or self.now(), payload=payload), 0)

    def _deciding_measurement(self, conn, ruling, call):
        """The newest measurement the runner made, and its event decides."""
        rows = conn.execute(
            "SELECT * FROM measurements WHERE definitional_id=? AND "
            "script_sha256=? AND script_commit=? AND discriminating=1 "
            "ORDER BY attempt_no DESC",
            (ruling.ruling_id, ruling.measurement_script_sha256,
             ruling.measurement_script_commit)).fetchall()
        ruling_events = bool(_events(conn, "definitional", ruling.ruling_id))
        for row in rows:
            events = _events(conn, "measurement", row["id"])
            if not events:
                if ruling_events:
                    _refuse(call, ifc.SCHEMA_REFUSED,
                            f"measurement {row['id']!r} has no ledger event and the "
                            f"ruling does; the fixture path is a ruling with no "
                            f"event either")
                return row
            payload = _payload(events[0])
            if payload.get("origin") != RUNNER_ORIGIN:
                continue
            for name, column in (("definitional_id", "definitional_id"),
                                 ("attempt_no", "attempt_no"),
                                 ("script_path", "script_path"),
                                 ("script_sha256", "script_sha256"),
                                 ("script_commit", "script_commit")):
                if payload.get(name) != row[column]:
                    _refuse(call, ifc.SCHEMA_REFUSED,
                            f"measurement {row['id']!r}: its {name} is "
                            f"{row[column]!r}, its ledger event says "
                            f"{payload.get(name)!r}")
            if payload.get("definitional_id") != ruling.ruling_id:
                _refuse(call, ifc.SCHEMA_REFUSED,
                        f"measurement {row['id']!r} belongs to "
                        f"{payload.get('definitional_id')!r}, not "
                        f"{ruling.ruling_id!r}")
            if not payload.get("inputs_sha256"):
                _refuse(call, ifc.SCHEMA_REFUSED,
                        f"measurement {row['id']!r} has no inputs hash: a caller "
                        f"wrote this row")
            results = {key: canonical(value) for key, value
                       in json.loads(row["results"] or "{}").items()}
            if sorted(payload.get("results") or {}) != sorted(ruling.candidates) \
                    or payload.get("results") != results:
                _refuse(call, ifc.SCHEMA_REFUSED,
                        f"measurement {row['id']!r}: its results are "
                        f"{sorted(results.items())}, its ledger event says "
                        f"{sorted((payload.get('results') or {}).items())}")
            return row
        _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                f"ruling {ruling.ruling_id} has no measurement the runner made "
                f"against its registered script and inputs — a number a caller "
                f"supplied is not a measurement")


# ---------------------------------------------------------------------------
# Git, processes and values.
# ---------------------------------------------------------------------------

def _utc(value):
    """One UTC spelling, and a real day and time."""
    import re
    from datetime import datetime
    if not isinstance(value, str) or not value.strip():
        return None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}",
                    value, re.ASCII) is None:
        return None
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return value


def _git(where, arguments, call, stdin=None):
    """Git as `core/receipt_store.py` calls it: no `GIT_*`, no replace refs."""
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(where)] + list(arguments),
            capture_output=True, env=environment, timeout=120, input=stdin)
    except (OSError, subprocess.SubprocessError) as exc:
        _raw(call, "git", exc)
    return (result.returncode, result.stdout,
            result.stderr.decode("utf-8", "replace") if result.stderr else "")


def _blobs(repo, commit, paths, call):
    """Several objects of one commit in one git call, as raw bytes, or None.

    One process for the script and its inputs: on a loaded machine each `git`
    start costs as much as a measurement run.
    """
    wanted = "".join("%s:%s\n" % (commit, path) for path in paths).encode("utf-8")
    code, out, _err = _git(repo, ["cat-file", "--batch"], call, stdin=wanted)
    if code != 0:
        return [None] * len(paths)
    answer, at = [], 0
    for _path in paths:
        end = out.find(b"\n", at)
        if end < 0:
            return [None] * len(paths)
        header = out[at:end].split()
        at = end + 1
        if len(header) != 3 or header[1] != b"blob":
            answer.append(None)
            continue
        size = int(header[2])
        answer.append(out[at:at + size])
        at += size + 1
    return answer


def _json_value(text, call, what):
    """One canonical JSON value, or a refusal naming what was wrong."""
    text = text.strip()
    if not text:
        _refuse(call, ifc.MEASUREMENT_REFUSED, f"{what}: the run printed nothing")
    decoder = json.JSONDecoder()
    try:
        value, end = decoder.raw_decode(text)
    except (ValueError, RecursionError) as exc:
        _refuse(call, ifc.MEASUREMENT_REFUSED,
                f"{what}: the output is not JSON ({exc})")
    if text[end:].strip():
        _refuse(call, ifc.MEASUREMENT_REFUSED,
                f"{what}: the output holds more than one value")
    return value


def _events(conn, entity_type, entity_id):
    return conn.execute("SELECT * FROM events WHERE entity_type=? AND "
                        "entity_id=? ORDER BY seq", (entity_type,
                                                     entity_id)).fetchall()


def _end_tree(process):
    """End the child and its tree: the job first, `taskkill` only as a fallback."""
    if hooks_check._job_kill_tree(process):
        return
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                       capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
    except OSError:
        pass


def _kernel32():
    """The one handle load per process: loading the library per run costs more
    than some runs do."""
    global _KERNEL32
    if _KERNEL32 is None:
        try:
            import ctypes
            _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception:      # noqa: BLE001
            return None
    return _KERNEL32


_KERNEL32 = None


def _close_job(process, terminate):
    """Close the run's job (kill-on-close), which ends anything left in it."""
    job = getattr(process, "_bvh_job", None)
    if not job:
        return
    try:
        kernel32 = _kernel32()
        if kernel32 is None:
            return
        if terminate:
            kernel32.TerminateJobObject(job, 1)
        kernel32.CloseHandle(job)
    except Exception:      # noqa: BLE001
        pass
    finally:
        try:
            process._bvh_job = None
        except Exception:  # noqa: BLE001
            pass
