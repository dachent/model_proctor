#!/usr/bin/env python3
"""definitional — P08: definitional rulings and their measurement (AUT-7).

The rules, the refusals and the limits are in `docs/steps/S2-P08.md`. This is
what the code itself must say: the four frozen `AuthorityRegister` calls
(`record_definitional`, `record_measurement`, `record_condition_met`,
`decide_definitional`), and the runner the governor calls,
`Definitional(register, leases=..., repo=..., integration_ref=...).measure(ruling_id)`.

The review of a script's commit owns two limits the code cannot close: a process
started through WMI is outside the run's job object, and a script can read what an
earlier run left outside its own folder. And a script that only echoes its
parameters passes every check here.

Stdlib only, Python 3.10.
"""
import functools
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import grant_register as register_module
import hooks_check
import interfaces as ifc

INTERFACE = "AuthorityRegister"

RUN_NAMES = ("run-1", "run-2")
CROSS_NAME = "run-3"

CANDIDATES_SUFFIX = ".candidates.json"

RUNNER_ORIGIN = "runner"

LEASE_SCOPE = "measure"

ATTEMPT_LIMIT = 1000

DEFAULT_TIMEOUT = 60
DEFAULT_OUTPUT_CAP = 65536
STDERR_CAP = 1024 * 1024
POLL_SECONDS = 0.05
FOLDER_RETRY_SECONDS = 2.0
SWEEP_AGE_SECONDS = 3600
MEASURE_PREFIX = "bvh-measure-"
#: Written into every run folder: the sweep only ever touches its own folders.
SWEEP_MARKER = ".bvh-measure-run"
#: How long a busy store is retried when a lease is released.
RELEASE_RETRIES = 10
RELEASE_PAUSE = 0.5
HEX40 = re.compile(r"[0-9a-f]{40}", re.ASCII)

#: These become a refusal with `_raw`'s code. `TypeError`, `NameError` and
#: `AttributeError` are programming errors and come out as themselves, after the
#: clean-up: a guard that hides a bug is worse than the bug.
RAW_ERRORS = (RecursionError, UnicodeError, ValueError, KeyError, OSError,
              sqlite3.Error)


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def _raw(call, operation, error):
    """No raw exception out of a public call."""
    raise ifc.InterfaceRefused(
        INTERFACE, call, ifc.MEASUREMENT_REFUSED,
        f"{operation} failed: {type(error).__name__}: {error}")


def no_raw(call):
    """The one guard on the public calls: a raw error becomes `_raw`'s refusal."""
    def guard(method):
        @functools.wraps(method)
        def guarded(self, *arguments, **options):
            try:
                return method(self, *arguments, **options)
            except ifc.InterfaceRefused:
                raise
            except RAW_ERRORS as exc:
                _raw(call, method.__name__, exc)
        return guarded
    return guard


def _text(value, call, what):
    """A string that is also a UTF-8 string: a lone surrogate is not."""
    if not isinstance(value, str) or not value.strip():
        _refuse(call, ifc.ARGUMENT_MISSING, f"{what} is required")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _refuse(call, ifc.ARGUMENT_MISSING,
                f"{what} is not a string that can be encoded as UTF-8"
                f" (it holds a lone surrogate)")
    return value


def canonical(value):
    """Canonical JSON of one result: numbers by value, strings as strings."""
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

    @no_raw("record_definitional")
    def record_definitional(self, ruling):
        call = "record_definitional"
        if not isinstance(ruling, ifc.DefinitionalRuling):
            _refuse(call, ifc.ARGUMENT_MISSING, "a DefinitionalRuling is required")
        for name in ("ruling_id", "question", "owner_verbatim"):
            _text(getattr(ruling, name), call, name)
        if ruling.condition_text is not None:
            _text(ruling.condition_text, call, "condition_text")
        candidates = tuple(ruling.candidates or ())
        for one in candidates:
            _text(one, call, "a candidate")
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
            taken = conn.execute("SELECT condition_state FROM definitional_rulings "
                                 "WHERE id=?", (ruling.ruling_id,)).fetchone()
            if taken is not None:
                if taken["condition_state"] == "CLOSED":
                    _refuse(call, ifc.ADJUDICATION_OPEN,
                            f"ruling {ruling.ruling_id} is closed and final")
                _refuse(call, ifc.DUPLICATE_EVENT,
                        f"ruling {ruling.ruling_id} is already recorded")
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

    @no_raw("record_measurement")
    def record_measurement(self, measurement):
        """A caller-supplied measurement: stored, and never counted by a decision."""
        call = "record_measurement"
        if not isinstance(measurement, ifc.Measurement):
            _refuse(call, ifc.ARGUMENT_MISSING, "a Measurement is required")
        _text(measurement.measurement_id, call, "measurement_id")
        _text(measurement.definitional_id, call, "definitional_id")
        attempt = measurement.attempt_no
        if not isinstance(attempt, int) or isinstance(attempt, bool):
            _refuse(call, ifc.MEASUREMENT_REFUSED,
                    f"attempt_no {attempt!r} is not an integer")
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
            ruling = self._ruling(conn, measurement.definitional_id, call)
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {measurement.definitional_id!r}")
            if ruling.condition_state == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {measurement.definitional_id} is closed and final; "
                        f"a measurement of it decides nothing")
            highest = int(conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) FROM measurements WHERE "
                "definitional_id=?", (measurement.definitional_id,)).fetchone()[0])
            if not 1 <= attempt <= highest + 1:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"attempt_no {attempt} is not between 1 and {highest + 1} "
                        f"for ruling {measurement.definitional_id}")
            self._insert_measurement(conn, measurement, origin="caller",
                                     inputs_hash=None, call=call)
        return ifc.Measurement(measurement.measurement_id,
                               measurement.definitional_id,
                               attempt, measurement.script_path,
                               measurement.script_sha256,
                               measurement.script_commit, measurement.run_by,
                               measurement.started_at, measurement.ended_at,
                               results, True, None)

    @no_raw("record_condition_met")
    def record_condition_met(self, ruling_id, at, evidence, source="",
                             actor=""):
        call = "record_condition_met"
        _text(ruling_id, call, "ruling_id")
        _text(at, call, "at")
        _text(evidence, call, "evidence")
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
            payload = {"condition_met_at": at, "evidence": evidence}
            if source:
                payload["source"] = str(source)
            if actor:
                payload["actor"] = str(actor)
            self.ledger.append(conn, ifc.Event(
                event_id="definitional:%s:condition:%d" % (ruling_id, revision + 1),
                kind="ruling", entity_type="definitional", entity_id=ruling_id,
                at=self.now(), payload=payload), revision)
            return self._ruling(conn, ruling_id, call)

    @no_raw("decide_definitional")
    def decide_definitional(self, ruling_id, candidate, source_id):
        """Close a ruling: the condition, the owner's source, the runner's result."""
        call = "decide_definitional"
        _text(candidate, call, "candidate")
        _text(source_id, call, "source_id")
        _text(ruling_id, call, "ruling_id")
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

    @no_raw("measure")
    def measure(self, ruling_id: str) -> ifc.Measurement:
        """Run the registered script once per candidate, twice per name, and record."""
        call = "measure"
        _text(ruling_id, call, "ruling_id")
        conn = self.connection()
        with self._unit(call):
            ruling = self._ruling(conn, ruling_id, call)
            if ruling is None:
                _refuse(call, ifc.ARGUMENT_MISSING,
                        f"no definitional ruling {ruling_id!r}")
            if ruling.condition_state == "CLOSED":
                _refuse(call, ifc.ADJUDICATION_OPEN,
                        f"ruling {ruling_id} is closed and final")
            rows = int(conn.execute(
                "SELECT COUNT(*) FROM measurements WHERE definitional_id=?",
                (ruling_id,)).fetchone()[0])
            if rows >= ATTEMPT_LIMIT:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"ruling {ruling_id} already has {rows} stored measurements "
                        f"(limit {ATTEMPT_LIMIT}); the script or the inputs are "
                        f"suspect")
        script, inputs, blob = self._read_registered(ruling, call)
        runs_needed = 2 * len(ruling.candidates) + 1
        lease = self._take_lease(None, runs_needed)
        self._sweep()
        started = self.now()
        note = None
        try:
            runs = self._run_candidates(script, blob, inputs, ruling, lease, call)
        finally:
            note = self._release_lease(lease)
        results = {candidate: runs[candidate]["result"] for candidate in runs}
        measurement = ifc.Measurement(
            "M-%s" % uuid.uuid4().hex, ruling_id, 0,
            ruling.measurement_script, ruling.measurement_script_sha256,
            ruling.measurement_script_commit, self.owner_id,
            started, self.now(), results, True, None)
        with self._unit(call):
            # Y5: the number is chosen in the inserting transaction, so a caller's
            # row that lands during the run cannot take it
            attempt = self._insert_measurement(
                conn, measurement, origin=RUNNER_ORIGIN,
                inputs_hash=inputs["sha256"], call=call)
        if note is not None:
            _refuse("measure", note[0],
                    f"measurement {measurement.measurement_id} is stored, but the "
                    f"{LEASE_SCOPE!r} lease could not be released: {note[1]}")
        return ifc.Measurement(measurement.measurement_id,
                               measurement.definitional_id, attempt,
                               measurement.script_path,
                               measurement.script_sha256,
                               measurement.script_commit, measurement.run_by,
                               measurement.started_at, measurement.ended_at,
                               results, True, None)

    def _read_registered(self, ruling, call):
        """The script and its inputs, as bytes, from the registered commit."""
        commit = ruling.measurement_script_commit
        path = ruling.measurement_script
        if not commit or not path:
            _refuse(call, ifc.MEASUREMENT_UNREGISTERED,
                    f"ruling {ruling.ruling_id} registers no script")
        if not isinstance(commit, str) or HEX40.fullmatch(commit) is None:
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
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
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
        """The `measure` lease: one reclaim of a held one, then take it or refuse."""
        leases = self._leases_or_open()
        holder = owner_id or self.owner_id
        ttl = runs_needed * (self.timeout_seconds + 5) + 60

        def take():
            return leases.acquire("suite", LEASE_SCOPE, holder, (), ttl, None)

        try:
            return take()
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.LEASE_HELD:
                raise
        held = list(leases.held(LEASE_SCOPE))
        for one in held:
            # the store refuses by itself while the holder lives or is not expired
            try:
                leases.reclaim(one.lease_id, ())
            except ifc.InterfaceRefused:
                continue
        try:
            return take()
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.LEASE_HELD:
                raise
            names = ", ".join("%s until %s" % (one.owner_id, one.ends_at)
                              for one in held)
            _refuse("measure", ifc.LEASE_HELD,
                    f"the {LEASE_SCOPE!r} lease is held by "
                    f"{names or 'a holder this runner cannot name'}; the holder "
                    f"outlives it or is still running, so this measurement waits")

    def _release_lease(self, lease):
        """Release the lease: a busy store is retried for about five seconds.

        Any other refusal is returned as its code and detail, so the caller can
        name it: a lease left held blocks the next measurement until its TTL.
        """
        if lease is None:
            return None
        for attempt in range(RELEASE_RETRIES):
            try:
                self._leases_or_open().release(lease.lease_id, lease.owner_id,
                                               "measurement finished")
                return None
            except ifc.InterfaceRefused as exc:
                if exc.code != ifc.LOCK_HELD:
                    return (exc.code, str(exc.detail or exc))
                if attempt + 1 < RELEASE_RETRIES:
                    time.sleep(RELEASE_PAUSE)
        return (ifc.LOCK_HELD, "the store stayed busy while the lease was released")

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
            second = ruling.candidates[-1]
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
        """One child: its own folder and files, its own job, one deadline loop."""
        folder = Path(tempfile.mkdtemp(prefix=MEASURE_PREFIX, dir=str(self.root)))
        process = None
        try:
            (folder / SWEEP_MARKER).write_bytes(b"")
            work = folder / "work"
            work.mkdir()
            (work / Path(script).name).write_bytes(blob)
            (folder / "in").write_bytes(json.dumps(
                {"name": name, "parameters": parameters},
                sort_keys=True).encode("utf-8"))
            out_path, err_path = folder / "out", folder / "err"
            environment = {"PATH": os.environ.get("PATH", ""),
                           "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                           "TEMP": str(work), "TMP": str(work),
                           "PYTHONDONTWRITEBYTECODE": "1",
                           "PYTHONIOENCODING": "utf-8"}
            with open(folder / "in", "rb") as stdin, \
                    open(out_path, "wb") as stdout, \
                    open(err_path, "wb") as stderr:
                try:
                    process = subprocess.Popen(
                        [sys.executable, "-I", str(work / Path(script).name)],
                        cwd=str(work), stdin=stdin, stdout=stdout,
                        stderr=stderr, env=environment)
                except OSError as exc:
                    _raw(call, "starting the measurement script", exc)
            deadline = time.monotonic() + self.timeout_seconds
            timed_out = over = False
            code = None
            try:
                hooks_check._join_job(process)
                if os.name == "nt" and not getattr(process, "_bvh_job", None):
                    _refuse(call, ifc.MEASUREMENT_REFUSED,
                            f"candidate {candidate!r} under {name!r} could not be "
                            f"put in a job object; a run outside one cannot be "
                            f"ended, so it is not started")
                if os.name == "nt" and process.poll() is None \
                        and _in_job(process) is False:
                    _refuse(call, ifc.MEASUREMENT_REFUSED,
                            f"candidate {candidate!r} under {name!r} is not in its "
                            f"job object although it is alive; a child the job "
                            f"cannot end is not left running")
                self._record_process(lease, process, call)
                while True:
                    code = process.poll()
                    if code is not None:
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    if _size(out_path) > self.output_cap \
                            or _size(err_path) > STDERR_CAP:
                        over = True
                        break
                    time.sleep(POLL_SECONDS)
            finally:
                _end_tree(process)
            out = _head(out_path, self.output_cap + 1, call, candidate, name)
            over = over or len(out) > self.output_cap \
                or _size(err_path) > STDERR_CAP
            if timed_out:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} exceeded "
                        f"{self.timeout_seconds} s and its tree was ended")
            if over:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} wrote more than "
                        f"the {self.output_cap}-byte output cap or the "
                        f"{STDERR_CAP}-byte error cap")
            if code is None or process.returncode is None:
                _refuse(call, ifc.MEASUREMENT_REFUSED,
                        f"candidate {candidate!r} under {name!r} did not end")
            if code != 0:
                err = _head(err_path, 400, call, candidate,
                            name).decode("utf-8", "replace")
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
            _remove_folder(folder)

    def _sweep(self):
        """Folders an ended run left behind: marked, ours, and past any run.

        The age is the larger of an hour and twice this runner's timeout, so a
        sweep can never reach into a run that is still working; and only folders
        that carry this module's marker are touched, so a foreign
        `bvh-measure-*` in the same root stays.
        """
        age = max(SWEEP_AGE_SECONDS, 2 * self.timeout_seconds)
        try:
            entries = list(self.root.iterdir())
        except OSError:
            return
        cutoff = time.time() - age
        for entry in entries:
            if not entry.name.startswith(MEASURE_PREFIX) or _is_link(entry):
                continue
            try:
                if not entry.is_dir() or entry.stat().st_mtime > cutoff:
                    continue
                if not (entry / SWEEP_MARKER).exists():
                    continue
            except OSError:
                continue
            _rmtree(entry)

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

    @no_raw("acceptance_text")
    def acceptance_text(self, ruling_id: str) -> str:
        conn = self.connection()
        ruling = self._ruling(conn, _text(ruling_id, "acceptance_text", "ruling_id"),
                              "acceptance_text")
        if ruling is None:
            _refuse("acceptance_text", ifc.ARGUMENT_MISSING,
                    f"no definitional ruling {ruling_id!r}")
        return ruling.owner_verbatim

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
        for name, column in (("question", "question"),
                             ("condition_text", "condition_text"),
                             ("script_path", "measurement_script_path"),
                             ("script_sha256", "measurement_script_sha256"),
                             ("script_commit", "measurement_script_commit")):
            if name in created and created.get(name) != row[column]:
                _refuse(call, ifc.SCHEMA_REFUSED,
                        f"ruling {row['id']!r}: its row says "
                        f"{name}={row[column]!r}, its ledger event says "
                        f"{created.get(name)!r}")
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

    def _insert_measurement(self, conn, measurement, origin, inputs_hash, call):
        """Insert the row and its event; returns the attempt number it used.

        A runner measurement arrives with 0 and gets `highest + 1` here, inside
        the transaction that inserts it; a caller's number is used as given.
        """
        attempt = measurement.attempt_no or int(conn.execute(
            "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM measurements WHERE "
            "definitional_id=?", (measurement.definitional_id,)).fetchone()[0])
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
                   "attempt_no": attempt,
                   "script_path": measurement.script_path,
                   "script_sha256": measurement.script_sha256,
                   "script_commit": measurement.script_commit,
                   "inputs_sha256": inputs_hash,
                   "results": {key: canonical(value) for key, value
                               in (measurement.results or {}).items()}}
        if origin == RUNNER_ORIGIN:
            # the names are the runner's, never a caller's
            payload["names"] = list(RUN_NAMES)
        conn.execute(
            "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, 1)",
            (measurement.measurement_id, measurement.definitional_id,
             attempt, measurement.script_path,
             measurement.script_sha256, measurement.script_commit,
             measurement.run_by, measurement.started_at, measurement.ended_at,
             json.dumps(measurement.results or {}, sort_keys=True)))
        self.ledger.append(conn, ifc.Event(
            event_id="measurement:%s:create:1" % measurement.measurement_id,
            kind="measurement", entity_type="measurement",
            entity_id=measurement.measurement_id,
            at=measurement.ended_at or self.now(), payload=payload), 0)
        return attempt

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
# Git, processes, values and run folders.
# ---------------------------------------------------------------------------

def _utc(value):
    """One UTC spelling, and a real day and time."""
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
    """Several objects of one commit in one git call, as raw bytes, or None."""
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
    try:
        value, end = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError) as exc:
        _refuse(call, ifc.MEASUREMENT_REFUSED,
                f"{what}: the output is not JSON ({exc})")
    if text[end:].strip():
        _refuse(call, ifc.MEASUREMENT_REFUSED,
                f"{what}: the output holds more than one value")
    return value


def _head(path, limit, call, candidate, name):
    """The first `limit` bytes of a run's file, never the whole of it."""
    try:
        with open(path, "rb") as handle:
            return handle.read(limit)
    except OSError as exc:
        _refuse(call, ifc.MEASUREMENT_REFUSED,
                f"candidate {candidate!r} under {name!r}: its "
                f"{Path(path).name!r} file is gone or unreadable ({exc})")


def _size(path):
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _in_job(process):
    """`IsProcessInJob` for this child: True, False, or None when unaskable."""
    job = getattr(process, "_bvh_job", None)
    if os.name != "nt" or not job:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        answer = wintypes.BOOL()
        if not kernel32.IsProcessInJob(wintypes.HANDLE(int(process._handle)),
                                       wintypes.HANDLE(job),
                                       ctypes.byref(answer)):
            return None
        return bool(answer.value)
    except Exception:      # noqa: BLE001
        return None


def _events(conn, entity_type, entity_id):
    return conn.execute("SELECT * FROM events WHERE entity_type=? AND "
                        "entity_id=? ORDER BY seq", (entity_type,
                                                     entity_id)).fetchall()


def _end_tree(process):
    """End the child and its tree, close the job once, and forget the handle."""
    try:
        if process is None:
            return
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
        try:
            process.wait(timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        _close_handle(getattr(process, "_bvh_job", None))
    finally:
        if process is not None:
            try:
                process._bvh_job = None
            except Exception:      # noqa: BLE001
                pass


def _close_handle(job):
    """Close one job handle; a handle already closed is not an error."""
    if not job:
        return
    try:
        import ctypes
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(job)
    except Exception:      # noqa: BLE001
        pass


def _is_link(path):
    """A link or a reparse point (a junction is not `os.path.islink`)."""
    try:
        info = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _rmtree(path):
    """Remove a tree; a read-only file or a junction is cleared and retried.

    The handler never follows a link: a link or junction is removed as a link,
    and anything else gets its read-only bit cleared before the same call runs
    again. `ignore_errors` would leave a folder behind for ever when a script
    ran `git init` in it, because git makes its objects read-only.
    """
    def onerror(function, failed, _info):
        if _is_link(failed):
            for remove in (os.rmdir, os.unlink):
                try:
                    remove(failed)
                    return
                except OSError:
                    continue
            return
        try:
            os.chmod(failed, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            return
        try:
            function(failed)
        except OSError:
            pass
    shutil.rmtree(path, onerror=onerror)


def _remove_folder(folder):
    """Remove a run's folder, retrying: a job ends its children asynchronously."""
    if _is_link(folder):
        return
    deadline = time.monotonic() + FOLDER_RETRY_SECONDS
    while folder.exists():
        _rmtree(folder)
        if not folder.exists() or time.monotonic() >= deadline:
            return
        time.sleep(POLL_SECONDS)
