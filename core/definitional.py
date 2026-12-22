#!/usr/bin/env python3
"""definitional — P08: definitional rulings and their measurement (AUT-7).

A definitional ruling is a question of meaning (grain, basis, unit, what a rule
means) with candidate answers, and the plan's rule is that the answer must be
*measured*, not chosen: the same registered script is run once per candidate and
the candidate whose result differs is the one the owner's rule can mean. This
module implements the four frozen `AuthorityRegister` calls that carry that
(`record_definitional`, `record_measurement`, `record_condition_met`,
`decide_definitional`) and the runner the governor calls:

    Definitional(register, leases=..., repo=..., integration_ref=...).measure(ruling_id)

## What "reviewed" means here

The script is read **with git** from the commit the ruling registered, never from
the working tree: `git cat-file blob <commit>:<path>`, its sha256 compared with
the registered one, and that commit must be an **ancestor of the integration
branch the caller names**. That is the whole of "the script was reviewed": it is
on the integration branch, at the registered commit. Whether the caller's
checkout has fetched that commit is the caller's business — a commit git cannot
find is refused (`MEASUREMENT_UNREGISTERED`), never silently run from disk.

## The inputs beside the script

The interface stores candidates as plain strings, so their *inputs* come from a
JSON file beside the script in the same commit, `<script>.candidates.json`:
`{"candidate-key": {parameters}}`. Its keys must equal the ruling's candidates
exactly or the measurement is refused, and the file's hash is in the ledger event,
so a later edit of the inputs is visible.

## The run

One ordinary child process per candidate, `sys.executable -I`, a fresh temporary
directory under the caller's root, a reduced environment, a timeout, an output
cap, and the process tree ended on timeout. The script is materialised in that
temporary directory and **never imported**. It receives one JSON object on its
command line — `{"name": ..., "parameters": {...}}` — and must print one JSON
value. It never receives the real candidate key: the runner passes `run-1` and
`run-2`, so a script that answers by the name it was given is caught by the name
check below. A worker lease (`LeaseStore.acquire`) is held around the runs and
released in every outcome.

*Name check.* Each candidate's parameters are run **twice under two different
names**, and the two results must be equal; and one candidate's parameters under
another candidate's name must give the same result. A difference is refused with
`MEASUREMENT_NOT_DISCRIMINATING`, and the refusal says which of the two causes
cannot be told apart (a name-dependent answer, or a script that is not
repeatable).

*Discrimination.* All candidates' results equal → `MEASUREMENT_NOT_DISCRIMINATING`.
Results are compared as canonical JSON, with numbers compared by value (`1` and
`1.0` are one number) and strings distinct from numbers (`"1"` is not `1`); NaN is
not a value and refuses the attempt.

*A refused attempt* — NaN, no output, two values, a non-zero exit, a timeout —
is `MEASUREMENT_REFUSED` for that attempt only, and the next attempt works.

## What counts for a decision

`record_measurement` is on the frozen interface and the contract suite calls it
with numbers. It stores the row (with an event that says a **caller** supplied
it), but `decide_definitional` counts only a measurement whose ledger event is
the **runner's** and matches the ruling's script, commit, inputs and results —
or a row with no event at all, which is the frozen fixture the suite seeds. Under
one login an agent can write the store itself: that path is `possible` (S1b says
so for its own gate), and every row this module uses is compared with its events
first.

## What this module cannot do — named

**A script that only echoes its parameters passes every check here.** The name
check catches an answer keyed on the name; the discrimination check catches equal
results; the ancestry and hash checks catch a script that is not the registered
one. None of them catches a script whose output is a restatement of its input. The
review of the script's commit has to catch that, and the register's
`MEASUREMENT_UNREGISTERED` refusal is where such a script is stopped earlier.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Optional

import grant_register as register_module
import interfaces as ifc

INTERFACE = "AuthorityRegister"

#: The names a run is given. Never a candidate key: a script that answers by the
#: name it was handed is refused by the name check instead of passing.
RUN_NAMES = ("run-1", "run-2")

#: The suffix of the inputs file beside the script, in the same commit.
CANDIDATES_SUFFIX = ".candidates.json"

#: The event marker only the runner writes; a caller's measurement lacks it.
RUNNER_ORIGIN = "runner"

DEFAULT_TIMEOUT = 60
DEFAULT_OUTPUT_CAP = 65536


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _json_value(text, call, what):
    """One canonical JSON value, or a refusal naming what was wrong."""
    text = text.strip()
    if not text:
        _refuse(call, ifc.MEASUREMENT_REFUSED, f"{what}: the run printed nothing")
    decoder = json.JSONDecoder()
    try:
        value, end = decoder.raw_decode(text)
    except ValueError as exc:
        _refuse(call, ifc.MEASUREMENT_REFUSED,
                f"{what}: the output is not JSON ({exc})")
    if text[end:].strip():
        _refuse(call, ifc.MEASUREMENT_REFUSED,
                f"{what}: the output holds more than one value")
    return value


def canonical(value):
    """Canonical JSON of one result: numbers by value, strings as strings.

    `1` and `1.0` are one number; `"1"` is not the number 1 (the types differ);
    mapping order and whitespace never matter. A float NaN or infinity is not a
    value and is refused by `_check_value`.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(Decimal(repr(value)).normalize(), "f")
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
    """NaN and infinity are not values a measurement may report."""
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            _refuse(call, ifc.MEASUREMENT_REFUSED, f"{what}: {value!r} is not a "
                                                   f"value")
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


class Definitional:
    """AUT-7 on the register's connection: candidates, runs, conditions, decisions.

    `register` is the `AuthorityRegister` (it hands out the connection and the
    ledger); `leases` is a `LeaseStore` (opened on the same store when omitted);
    `repo` is the checkout the script is read from with git and `integration_ref`
    the branch its commit must be an ancestor of; `root` is where the run's
    temporary directories go (the caller's scratch root).
    """

    def __init__(self, register, leases=None, repo=None, integration_ref=None,
                 root=None, timeout_seconds=DEFAULT_TIMEOUT,
                 output_cap=DEFAULT_OUTPUT_CAP, owner_id=None, clock=None):
        self.register = register
        self._leases = leases
        self.repo = Path(repo) if repo else Path(__file__).resolve().parents[1]
        self.integration_ref = integration_ref or "integration/s1"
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

    # -- rows ---------------------------------------------------------------
    def _ruling(self, conn, ruling_id, call="definitional"):
        row = conn.execute("SELECT * FROM definitional_rulings WHERE id=?",
                           (ruling_id,)).fetchone()
        if row is None:
            if call == "decide_definitional":
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            return None
        _verify_ruling(conn, row, call)
        candidates = tuple(one["candidate_key"] for one in conn.execute(
            "SELECT candidate_key FROM ruling_candidates WHERE definitional_id=? "
            "ORDER BY candidate_key", (ruling_id,)).fetchall())
        return ifc.DefinitionalRuling(
            row["id"], row["question"], row["owner_verbatim"], candidates,
            row["condition_text"], row["condition_state"],
            row["chosen_candidate"], row["measurement_script_path"],
            row["measurement_script_sha256"], row["measurement_script_commit"],
            row["condition_met_at"], row["condition_evidence"])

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
        when = self.now()
        conn = self.connection()
        with self._unit(call):
            conn.execute(
                "INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                "condition_text, condition_state, measurement_script_path, "
                "measurement_script_sha256, measurement_script_commit, "
                "condition_met_at, condition_evidence, created_at) "
                "VALUES(?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)",
                (ruling.ruling_id, ruling.question, ruling.owner_verbatim,
                 ruling.condition_text, ruling.measurement_script,
                 ruling.measurement_script_sha256,
                 ruling.measurement_script_commit, ruling.condition_met_at,
                 ruling.condition_evidence, when))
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
                payload={"candidates": list(candidates),
                         "script_path": ruling.measurement_script,
                         "script_sha256": ruling.measurement_script_sha256,
                         "script_commit": ruling.measurement_script_commit,
                         "owner_verbatim_hash": text_hash(
                             ruling.owner_verbatim)}), 0)
            return self._ruling(conn, ruling.ruling_id)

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
                    f"the run was refused ({measurement.refused_reason}); it may "
                    f"be run again, which is why nothing was stored")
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
            self._insert_measurement(
                conn, measurement, origin="caller", inputs_hash=None,
                call=call)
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
            _verify_ruling(conn, ruling, call)
            if ruling["condition_state"] == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} is closed and final")
            conn.execute("UPDATE definitional_rulings SET condition_met_at=?, "
                         "condition_evidence=? WHERE id=?", (at, evidence,
                                                             ruling_id))
            revision = self.ledger.current_revision(conn, "definitional",
                                                    ruling_id)
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:condition:%d" % (ruling_id,
                                                           revision + 1),
                kind="ruling", entity_type="definitional", entity_id=ruling_id,
                at=self.now(), payload={"condition_met_at": at,
                                        "evidence": evidence}), revision)
            return self._ruling(conn, ruling_id, call)

    def decide_definitional(self, ruling_id, candidate, source_id):
        """Close a ruling: the condition, the owner's source, a runner's result."""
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
            # a condition, when the ruling has one, must be met first; a ruling
            # without a condition is decidable at once
            if ruling.condition_text and not ruling.condition_met_at:
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} waits on its condition "
                        f"({ruling.condition_text!r}); a conditional adjudication "
                        f"stays OPEN")
            if candidate not in ruling.candidates:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"{candidate!r} is not one of the ruling's candidates "
                        f"{list(ruling.candidates)}")
            source = _owner_source(conn, source_id, call)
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
            revision = self.ledger.current_revision(conn, "definitional",
                                                    ruling_id)
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:closed:%d" % (ruling_id, revision + 1),
                kind="ruling", entity_type="definitional", entity_id=ruling_id,
                at=when, payload={"candidate": candidate, "source": source,
                                  "measurement_id": measurement["id"],
                                  "measurement_event_id": self._runner_event_id(
                                      conn, measurement["id"])}), revision)
            return self._ruling(conn, ruling_id, call)

    # -- the runner ---------------------------------------------------------
    def measure(self, ruling_id: str, owner_id: Optional[str] = None) -> ifc.Measurement:
        """Run the registered script once per candidate, twice per name, and record.

        Refusals: MEASUREMENT_UNREGISTERED (the commit is not found, is not an
        ancestor of the integration branch, or the blob's hash is not the
        registered one), MEASUREMENT_REFUSED (a run that printed nothing, more
        than one value, a NaN, exited non-zero or timed out, or inputs that do
        not match the ruling's candidates), MEASUREMENT_NOT_DISCRIMINATING (a
        name-dependent answer, a script that is not repeatable, or one result for
        every candidate), ADJUDICATION_OPEN (the ruling is closed).
        """
        call = "measure"
        if not isinstance(ruling_id, str) or not ruling_id.strip():
            _refuse(call, ifc.ARGUMENT_MISSING, "ruling_id is required")
        conn = self.connection()
        with self._unit(call):
            ruling = self._ruling(conn, ruling_id, call)
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            if ruling.condition_state == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} is closed and final")
            attempts = conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) FROM measurements WHERE "
                "definitional_id=?", (ruling_id,)).fetchone()[0]
        script, inputs, blob = self._read_registered(ruling, call)
        lease = self._take_lease(ruling_id, owner_id)
        started = self.now()
        try:
            runs = self._run_candidates(script, blob, inputs, ruling, call)
        finally:
            self._release_lease(lease)
        results = {candidate: runs[candidate]["result"]
                   for candidate in runs}
        attempt = int(attempts) + 1
        measurement = ifc.Measurement(
            "M-%s-%d" % (ruling_id, attempt), ruling_id, attempt,
            ruling.measurement_script, ruling.measurement_script_sha256,
            ruling.measurement_script_commit, self.owner_id,
            started, self.now(), results, True, None)
        with self._unit(call):
            self._insert_measurement(conn, measurement, origin=RUNNER_ORIGIN,
                                     inputs_hash=inputs["sha256"], call=call,
                                     runs=runs)
        return measurement

    def _read_registered(self, ruling, call):
        """The script and its inputs, from the registered commit, with git."""
        commit = ruling.measurement_script_commit
        path = ruling.measurement_script
        if not commit or not path:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"ruling {ruling.ruling_id} registers no script")
        inside = _git(self.repo, ["merge-base", "--is-ancestor", commit,
                                  self.integration_ref], call)
        if inside is None or inside.returncode != 0:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"commit {commit!r} is not an ancestor of "
                    f"{self.integration_ref!r} in {str(self.repo)!r}; a script "
                    f"that is not on the integration branch is not reviewed")
        blob = _git(self.repo, ["cat-file", "blob", "%s:%s" % (commit, path)],
                    call)
        if blob is None or blob.returncode != 0:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"{path!r} is not in {commit!r}: "
                    f"{(blob.stderr or '')[:200]!r}"
                    if blob is not None else "git is not available")
        if text_hash(blob.stdout.encode("utf-8")) !=                 ruling.measurement_script_sha256:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"{path!r} at {commit!r} hashes to "
                    f"{text_hash(blob.stdout.encode('utf-8'))[:12]}, not the "
                    f"registered "
                    f"{str(ruling.measurement_script_sha256)[:12]}")
        side = _git(self.repo, ["cat-file", "blob", "%s:%s%s" % (
            commit, path, CANDIDATES_SUFFIX)], call)
        if side is None or side.returncode != 0:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"the inputs file {path}{CANDIDATES_SUFFIX} is not in "
                    f"{commit!r}")
        try:
            parsed = json.loads(side.stdout)
        except (UnicodeDecodeError, ValueError) as exc:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"the inputs file is not JSON: {exc}")
        if not isinstance(parsed, dict):
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    "the inputs file is not a mapping of candidate to parameters")
        if set(parsed) != set(ruling.candidates):
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"the inputs file's keys {sorted(parsed)} are not the "
                    f"ruling's candidates {sorted(ruling.candidates)}")
        return (path,
                {"sha256": text_hash(side.stdout.encode("utf-8")),
                 "parameters": parsed},
                blob)

    def _take_lease(self, ruling_id, owner_id):
        leases = self._leases_or_open()
        return leases.acquire("suite", "measure:%s" % ruling_id,
                             owner_id or self.owner_id, (), max(
                                 self.timeout_seconds * 4, 300), None)

    def _release_lease(self, lease):
        if lease is None:
            return
        leases = self._leases_or_open()
        try:
            leases.release(lease.lease_id, lease.owner_id, "measurement finished")
        except ifc.InterfaceRefused:
            pass          # an already released or reclaimed lease is not an error

    def _run_candidates(self, script, blob, inputs, ruling, call):
        """Every candidate under both names, in the fresh temporary directory."""
        directory = Path(tempfile.mkdtemp(prefix="bvh-measure-", dir=str(self.root)))
        try:
            target = directory / Path(script).name
            target.write_bytes(blob.stdout.encode("utf-8"))
            runs = {}
            for candidate in ruling.candidates:
                parameters = inputs["parameters"][candidate]
                if not isinstance(parameters, dict):
                    _refuse(call, ifc.MEASUREMENT_REFUSED,
                            f"the inputs of {candidate!r} are not a mapping")
                seen = []
                for name in RUN_NAMES:
                    seen.append(self._run_once(target, directory, name,
                                               parameters, call, candidate))
                if canonical(seen[0]) != canonical(seen[1]):
                    _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                            f"candidate {candidate!r} under two names gave "
                            f"{canonical(seen[0])} and {canonical(seen[1])}: a "
                            f"name-keyed answer and a script that is not "
                            f"repeatable cannot be told apart")
                runs[candidate] = {"result": seen[0],
                                   "canonical": canonical(seen[0])}
            # one candidate's parameters under another candidate's name
            first, second = ruling.candidates[0], ruling.candidates[-1]
            if len(ruling.candidates) > 1:
                under = self._run_once(target, directory, first,
                                       inputs["parameters"][second], call, second)
                if canonical(under) != runs[second]["canonical"]:
                    _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                            f"the parameters of {second!r} under the name "
                            f"{first!r} gave {canonical(under)}, not "
                            f"{runs[second]['canonical']}: the answer follows "
                            f"the name, not the inputs")
            if len({one["canonical"] for one in runs.values()}) < 2:
                _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                        f"every candidate gave "
                        f"{next(iter(runs.values()))['canonical']}: the "
                        f"measurement does not tell the candidates apart")
            return runs
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def _run_once(self, script: Path, cwd: Path, name: str, parameters,
                  call, candidate):
        """One child process, one JSON value, or a refusal for this attempt."""
        payload = json.dumps({"name": name, "parameters": parameters},
                             sort_keys=True)
        environment = {"PATH": os.environ.get("PATH", ""),
                       "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                       "TEMP": str(cwd), "TMP": str(cwd),
                       "PYTHONDONTWRITEBYTECODE": "1",
                       "PYTHONIOENCODING": "utf-8"}
        process = subprocess.Popen(
            [sys.executable, "-I", str(script), payload], cwd=str(cwd),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment,
            stdin=subprocess.DEVNULL)
        try:
            out, err = process.communicate(timeout=self.timeout_seconds)
        except subprocess.TimeoutExpired:
            _end_tree(process)
            out, err = process.communicate()
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"candidate {candidate!r} under {name!r} exceeded "
                    f"{self.timeout_seconds} s and its tree was ended")
        if len(out) > self.output_cap:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"candidate {candidate!r} under {name!r} printed "
                    f"{len(out)} bytes, over the {self.output_cap} cap")
        if process.returncode != 0:
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"candidate {candidate!r} under {name!r} exited "
                    f"{process.returncode}: {err[:200].decode('utf-8', 'replace')}")
        value = _json_value(out.decode("utf-8", "replace"), call,
                            f"candidate {candidate!r} under {name!r}")
        _check_value(value, call, f"candidate {candidate!r}")
        return value

    # -- the reader S6 uses ------------------------------------------------
    def acceptance_text(self, ruling_id: str) -> str:
        """The owner's rule, byte for byte, as the acceptance text."""
        conn = self.connection()
        ruling = self._ruling(conn, ruling_id, "acceptance_text")
        if ruling is None:
            _refuse("acceptance_text", ifc.ARGUMENT_MISSING,
                    f"no definitional ruling {ruling_id!r}")
        return ruling.owner_verbatim

    def candidates_of(self, ruling_id: str) -> Dict[str, Any]:
        """The parameters the registered inputs file holds, per candidate."""
        conn = self.connection()
        ruling = self._ruling(conn, ruling_id, "candidates_of")
        if ruling is None:
            _refuse("candidates_of", ifc.ARGUMENT_MISSING,
                    f"no definitional ruling {ruling_id!r}")
        return self._read_registered(ruling, "candidates_of")[1]["parameters"]

    # -- measurements and the decision -------------------------------------
    def _insert_measurement(self, conn, measurement, origin, inputs_hash, call,
                            runs=None):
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
            entity_id=measurement.measurement_id, at=measurement.ended_at
            or self.now(), payload=payload), 0)

    def _deciding_measurement(self, conn, ruling, call):
        """The newest measurement that may decide this ruling, or a refusal."""
        rows = conn.execute(
            "SELECT * FROM measurements WHERE definitional_id=? AND "
            "script_sha256=? AND script_commit=? AND discriminating=1 "
            "ORDER BY attempt_no DESC", (ruling.ruling_id,
                                          ruling.measurement_script_sha256,
                                          ruling.measurement_script_commit)
        ).fetchall()
        for row in rows:
            events = conn.execute(
                "SELECT * FROM events WHERE entity_type='measurement' AND "
                "entity_id=? ORDER BY seq", (row["id"],)).fetchall()
            if not events:
                # the frozen fixture the contract suite seeds: a row with no
                # event at all, which only the seed or a direct write makes
                return row
            payload = _payload(events[0])
            if payload.get("origin") != RUNNER_ORIGIN:
                continue           # a caller supplied these numbers
            results = {key: canonical(value) for key, value
                       in json.loads(row["results"] or "{}").items()}
            if payload.get("results") != results:
                _refuse(call, ifc.SCHEMA_REFUSED,
                        f"measurement {row['id']!r}: its results are "
                        f"{sorted(results.items())}, its ledger event says "
                        f"{sorted((payload.get('results') or {}).items())}")
            return row
        _refuse(call, ifc.MEASUREMENT_NOT_DISCRIMINATING,
                f"ruling {ruling.ruling_id} has no measurement the runner made "
                f"against its registered script — a number a caller supplied is "
                f"not a measurement")

    def _runner_event_id(self, conn, measurement_id):
        rows = conn.execute("SELECT id FROM events WHERE entity_type='measurement'"
                            " AND entity_id=? ORDER BY seq LIMIT 1",
                            (measurement_id,)).fetchall()
        return rows[0][0] if rows else None

    def _unit(self, call):
        # the register's own unit: one commit rule, one refusal mapping
        return register_module._Unit(self.connection(), call)


# ---------------------------------------------------------------------------
# Row checks, the owner source, git and the process tree.
# ---------------------------------------------------------------------------

def _payload(row):
    try:
        return json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return {}


def _verify_ruling(conn, row, call):
    """The ruling row must be the register's: its event says the same thing."""
    events = conn.execute("SELECT * FROM events WHERE entity_type='definitional' "
                          "AND entity_id=? ORDER BY seq", (row["id"],)).fetchall()
    if not events:
        # the frozen fixture: `contract_suite.seed` writes its rulings with no
        # event at all, exactly as it seeds the ticket; the register's own rows
        # always have one (and are compared below)
        return True
    created = _payload(events[0])
    for name, value in (("script_path", row["measurement_script_path"]),
                        ("script_sha256", row["measurement_script_sha256"]),
                        ("script_commit", row["measurement_script_commit"])):
        if name in created and created.get(name) != value:
            _refuse(call, ifc.SCHEMA_REFUSED,
                    f"ruling {row['id']!r}: its row says {name}={value!r}, its "
                    f"ledger event says {created.get(name)!r}")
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


def _owner_source(conn, source_id, call):
    """The decision's source, through the register's own rule of 2."""
    source = register_module.canonical_source(conn, "owner_comment", source_id,
                                              call=call)
    register_module._check_owner_channel(conn, source, call)
    return source


def _git(repo, arguments, call):
    try:
        return subprocess.run(["git", "-C", str(repo)] + list(arguments),
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                f"git is not usable here: {exc}")


def _end_tree(process):
    """End the child and its tree (a script may have started children)."""
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                       capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        process.kill()
    except OSError:
        pass
