"""PROJ-758 spine: the derived sprint-set authority (owner directive 2026-11-10).

arguspilot source: dachent/argus-pilot@591a5e2873262a1f1e14dc4b31e4882d6aea9321
source path: src/selected_set.py
adaptations: packages/arguspilot/README.md (the port record).

The sprint set is DERIVED FROM LIVE JIRA STATUS "Selected for Development",
not from the PROJ-758 comment / spine.json key list (those are historical
provenance/metadata only and are never read here). The single derived
authority is selected_set.json on disk, minted by `resolve` from either a live
`acli jira workitem search --jql 'project = PROJ AND status = "Selected for
Development"' --json` read or an offline board snapshot. The project scope is
required: the status name is shared with other projects on the Jira site, so an
unscoped status search returns foreign keys (refused fail-closed as
`foreign_key`).

Shared API (other pods import this module):
    STATUS / SCHEMA_VERSION / FILENAME   constants
    digest_for(status, keys)             sha256 hex over the key set
    from_rows(rows, origin=None)         rows -> full record dict (refuses)
    live_rows(reader=None)               acli search rows; injected reader
                                         admitted only under selftest_gate
    write_set(rows, out=None, ...)       writes selected_set.json, confined to
                                         the scaffold root / OS temp dirs
    load(path=None) / keys(path=None)    fail-closed read of the record
    verify_board(snapshot, path=None)    board snapshot vs the resolved set

All failures are controlled: every refusal raises SelectedSetError with a
machine-readable `reason` (never an unhandled exception, never a fabricated
set). An injected reader callable outside selftest mode is refused
(injected_callback_not_permitted_in_production).
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import selftest_gate
from outbound_shape import OUT_DIR_DENY, _windows_short_path

ROOT = Path(__file__).parent
PROJECT = "PROJ"
STATUS = "Selected for Development"
SCHEMA_VERSION = 1
FILENAME = "selected_set.json"
SOURCE = "jira_status"
# The status name "Selected for Development" is NOT unique to this project on
# the shared Jira site (other projects use it too), so the live search MUST
# carry the project scope. An unscoped status search returns foreign keys and
# from_rows refuses them (foreign_key), leaving the documented resolve
# unusable.
LIVE_JQL = f'project = {PROJECT} AND status = "{STATUS}"'

_ANY_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")
_ARGUS_KEY_RE = re.compile(r"^PROJ-\d+$")
DONE = "Done"
BACKLOG = "Backlog"
# Non-sprint, non-executing statuses. `On Hold` is the repo contract's
# deliberate "parked" state (AGENTS.md: "Parked = Jira ticket ON HOLD"), so a
# parked ticket outside the sprint is lawful board state, not a straggler. Any
# OTHER non-Done status outside the set (In Progress, In Review, ...) still
# fails the board check: that would be in-flight work outside the sprint.
PARKED = "On Hold"
OUTSIDE_SET_OK = (BACKLOG, DONE, PARKED)

LIVE_ORIGIN = (f"live acli jira workitem search ({LIVE_JQL})")
SNAPSHOT_ORIGIN_SUFFIX = "(offline snapshot; refresh with `python selected_set.py resolve --live`)"


class SelectedSetError(Exception):
    """Controlled refusal. `reason` is machine-readable; str() is for humans."""

    def __init__(self, reason, message):
        super().__init__(f"{reason}: {message}")
        self.reason = reason


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def digest_for(status, keys):
    """sha256 hex over json.dumps({"status": ..., "keys": sorted(keys)},
    sort_keys=True) -- the digest that ties the record to its key set."""
    payload = json.dumps({"status": status, "keys": sorted(keys)},
                         sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _row_key_status(row, what="row"):
    """(key, status_name) from one Jira-shaped row; controlled refusal on a
    malformed row (fail closed -- never guessed, never skipped)."""
    if not isinstance(row, dict):
        raise SelectedSetError("malformed_row", f"{what} is not an object")
    key = row.get("key")
    fields = row.get("fields")
    if not isinstance(key, str) or not key:
        raise SelectedSetError("malformed_row", f"{what} has no string key")
    if not isinstance(fields, dict):
        raise SelectedSetError("malformed_row", f"{what} has no fields object")
    status = fields.get("status")
    if not isinstance(status, dict) or not isinstance(status.get("name"), str):
        raise SelectedSetError("malformed_row",
                               f"{what} has no fields.status.name string")
    return key, status["name"]


def _check_selected_key(key):
    if not isinstance(key, str) or not _ANY_KEY_RE.fullmatch(key or ""):
        raise SelectedSetError("malformed_key", f"selected key {key!r} is not a Jira key shape")
    if not _ARGUS_KEY_RE.fullmatch(key):
        raise SelectedSetError("foreign_key", f"selected key {key!r} is not a PROJ ticket")


def from_rows(rows, origin=None):
    """The full record dict derived from Jira search/board rows.

    Only rows whose fields.status.name == STATUS are kept; keys are sorted and
    deduped. Refuses (SelectedSetError) on rows that are not a list, any
    malformed row, a malformed or foreign key among the SELECTED rows, or an
    empty selected result (no_selected_tickets). Non-selected foreign/malformed
    statuses are out of scope: only the selected set is derived here."""
    if not isinstance(rows, list):
        raise SelectedSetError("rows_not_a_list",
                               f"expected a list of rows, got {type(rows).__name__}")
    selected = []
    for i, row in enumerate(rows):
        key, status = _row_key_status(row, what=f"row[{i}]")
        if status == STATUS:
            selected.append(key)
    if not selected:
        raise SelectedSetError(
            "no_selected_tickets",
            f"zero rows carry status {STATUS!r}; refusing to mint an empty set")
    for key in selected:
        _check_selected_key(key)
    keys = sorted(set(selected))
    return {
        "schema_version": SCHEMA_VERSION,
        "source": SOURCE,
        "status": STATUS,
        "resolved_at": _utc_now(),
        "origin": origin if origin is not None else "unspecified rows source",
        "keys": keys,
        "count": len(keys),
        "digest": digest_for(STATUS, keys),
    }


def _unwrap_rows(payload):
    """A JSON list, {"issues": [...]} or {"values": [...]} -> the row list;
    anything else is an unexpected_shape refusal."""
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for field in ("issues", "values"):
            if field in payload:
                rows = payload[field]
                break
        else:
            raise SelectedSetError(
                "unexpected_shape",
                f"search output object has no issues/values list: {sorted(payload)[:8]}")
    else:
        raise SelectedSetError(
            "unexpected_shape",
            f"search output is {type(payload).__name__}, not a list or object")
    if not isinstance(rows, list):
        raise SelectedSetError("unexpected_shape",
                               f"search rows are {type(rows).__name__}, not a list")
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SelectedSetError("unexpected_shape",
                                   f"search row[{i}] is {type(row).__name__}, not an object")
    return rows


def _default_live_reader():
    """One live read-only acli search; no output printed. A nonzero exit or
    transport failure raises, and live_rows converts it to a controlled
    refusal. The query is PROJECT-SCOPED (see LIVE_JQL) and PAGINATED: the
    status name is shared with other projects on the site, and acli's default
    page is 30 rows -- an unpaginated read silently truncates a larger sprint
    set into a wrong-but-valid digest."""
    p = subprocess.run(
        ["acli", "jira", "workitem", "search", "--jql",
         LIVE_JQL, "--paginate", "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"acli returncode {p.returncode}")
    return p.stdout


def live_rows(reader=None):
    """Row list from the live acli status search. Accepts a JSON list,
    {"issues": [...]} or {"values": [...]}. An injected reader callable is
    admitted ONLY under selftest_gate.active(); production refuses it. All
    failures are controlled SelectedSetError refusals."""
    if reader is not None and not selftest_gate.active():
        raise SelectedSetError(
            "injected_callback_not_permitted_in_production",
            "live_rows accepts an injected reader only in selftest mode")
    try:
        raw = reader() if reader is not None else _default_live_reader()
    except SelectedSetError:
        raise
    except Exception as exc:
        raise SelectedSetError("read_failed", f"reader failed: {exc}") from exc
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SelectedSetError("unparseable_output",
                                   f"reader output is not UTF-8: {exc}") from exc
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise SelectedSetError("unparseable_output",
                                   f"reader output is not JSON: {exc}") from exc
    return _unwrap_rows(raw)


def _validate_write_root(out_path):
    """The selected_set.json write target must sit under the scaffold root or
    an OS temp dir (case-insensitive, resolve()-based, 8.3-short-aware -- the
    same allowlist as jira_intake.validate_intake_root)."""
    raw = str(out_path)
    variants = [os.path.normcase(os.path.abspath(raw)),
                os.path.normcase(os.path.realpath(raw))]
    for v in variants:
        for tok in OUT_DIR_DENY:
            if tok in v:
                return False, f"forbidden_path_token:{tok}"
    allowed = set()
    for base in (ROOT, Path(tempfile.gettempdir())):
        for p in (str(base), os.path.realpath(str(base))):
            allowed.add(os.path.normcase(p))
            short = _windows_short_path(p)
            if short:
                allowed.add(os.path.normcase(short))
    for v in variants:
        parent = os.path.dirname(v.rstrip(os.sep))
        if not any(parent == a or parent.startswith(a + os.sep) for a in allowed):
            return False, f"outside_scaffold_or_os_temp:{v}"
    return True, "ok"


def write_set(rows, out=None, origin=None, reader=None):
    """Derive the record (from `rows`, or live via `reader` when rows is None)
    and write it to `out` (default: selected_set.json in the scaffold root).
    Returns the record. The write target is confined to the scaffold root /
    OS temp dirs; a forbidden target refuses before reading or writing
    anything."""
    if rows is None:
        rows = live_rows(reader=reader)
        if origin is None:
            origin = LIVE_ORIGIN
    record = from_rows(rows, origin=origin)
    out_path = Path(out) if out is not None else ROOT / FILENAME
    ok, why = _validate_write_root(out_path)
    if not ok:
        raise SelectedSetError("write_root_forbidden",
                               f"write target {out_path} refused: {why}")
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
    except OSError as exc:
        raise SelectedSetError("write_failed", f"cannot write {out_path}: {exc}") from exc
    return record


def load(path=None):
    """Fail-closed read of the selected-set record: validates schema_version,
    source, status, digest, count, and sorted-unique PROJ keys. Any
    problem raises SelectedSetError."""
    p = Path(path) if path is not None else ROOT / FILENAME
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SelectedSetError("missing_file", f"selected set not found: {p}") from None
    except UnicodeDecodeError as exc:
        raise SelectedSetError("unreadable_file", f"{p} is not UTF-8: {exc}") from exc
    except OSError as exc:
        raise SelectedSetError("unreadable_file", f"cannot read {p}: {exc}") from exc
    try:
        record = json.loads(text)
    except ValueError as exc:
        raise SelectedSetError("unparseable_file", f"{p} is not JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise SelectedSetError("not_a_record", f"{p} is not a JSON object")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise SelectedSetError("bad_schema_version",
                               f"expected {SCHEMA_VERSION}, got {record.get('schema_version')!r}")
    if record.get("source") != SOURCE:
        raise SelectedSetError("bad_source",
                               f"expected {SOURCE!r}, got {record.get('source')!r}")
    if record.get("status") != STATUS:
        raise SelectedSetError("bad_status",
                               f"expected {STATUS!r}, got {record.get('status')!r}")
    keys = record.get("keys")
    if not isinstance(keys, list) or not keys:
        raise SelectedSetError("bad_keys", f"keys is not a non-empty list: {keys!r}")
    for k in keys:
        if not isinstance(k, str) or not _ARGUS_KEY_RE.fullmatch(k or ""):
            raise SelectedSetError("bad_keys", f"key {k!r} is not a PROJ ticket key")
    if keys != sorted(set(keys)):
        raise SelectedSetError("bad_keys", "keys are not sorted-unique")
    if record.get("count") != len(keys):
        raise SelectedSetError("wrong_count",
                               f"count says {record.get('count')!r}, keys has {len(keys)}")
    if record.get("digest") != digest_for(STATUS, keys):
        raise SelectedSetError("tampered_digest",
                               "digest does not cover the recorded status+keys")
    if not isinstance(record.get("resolved_at"), str) or not record["resolved_at"]:
        raise SelectedSetError("bad_resolved_at", "resolved_at is missing")
    if not isinstance(record.get("origin"), str) or not record["origin"]:
        raise SelectedSetError("bad_origin", "origin is missing")
    return record


def keys(path=None):
    """The selected key list from the resolved record (fail closed)."""
    return load(path)["keys"]


def _snapshot_rows(snapshot):
    """Rows from a board snapshot: an already-loaded row list, or a path to a
    JSON file holding a list / {"issues": [...]} / {"values": [...]}."""
    if isinstance(snapshot, (list, tuple)):
        rows = list(snapshot)
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                raise SelectedSetError("unexpected_snapshot_shape",
                                       f"snapshot row[{i}] is {type(row).__name__}")
        return rows
    if not isinstance(snapshot, (str, Path)):
        raise SelectedSetError("unexpected_snapshot_shape",
                               f"snapshot is {type(snapshot).__name__}, not a list or path")
    p = Path(snapshot)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SelectedSetError("missing_snapshot", f"board snapshot not found: {p}") from None
    except UnicodeDecodeError as exc:
        raise SelectedSetError("unreadable_snapshot", f"{p} is not UTF-8: {exc}") from exc
    except OSError as exc:
        raise SelectedSetError("unreadable_snapshot", f"cannot read {p}: {exc}") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise SelectedSetError("unparseable_snapshot", f"{p} is not JSON: {exc}") from exc
    try:
        return _unwrap_rows(payload)
    except SelectedSetError as exc:
        raise SelectedSetError("unexpected_snapshot_shape", str(exc).split(": ", 1)[-1]) from exc


def verify_board(snapshot, path=None):
    """Compare a board snapshot's rows against the resolved selected set.

    Every key of the set must be Selected for Development on the board (a key
    missing from the snapshot counts as wrong status); every non-Done key NOT
    in the set must be a non-executing status -- Backlog, Done, or the repo
    contract's parked state On Hold; and no key outside the set may be Selected
    (extra_selected -- the set is stale and must be re-resolved). Returns
    {"ok", "selected", "count", "wrong_status", "non_selected_not_backlog",
    "extra_selected"}; ok is True only when all three problem lists are
    empty."""
    selected = keys(path)
    selected_set = set(selected)
    status_map = {}
    rows = _snapshot_rows(snapshot)
    for i, row in enumerate(rows):
        key, status = _row_key_status(row, what=f"snapshot row[{i}]")
        if key in status_map and status_map[key] != status:
            raise SelectedSetError(
                "conflicting_snapshot_key",
                f"{key} appears twice with statuses {status_map[key]!r} and {status!r}")
        status_map[key] = status
    wrong_status = [[k, status_map.get(k)] for k in selected
                    if status_map.get(k) != STATUS]
    non_selected_not_backlog = [[k, s] for k, s in sorted(status_map.items())
                                if k not in selected_set
                                and s not in OUTSIDE_SET_OK]
    extra_selected = [k for k, s in sorted(status_map.items())
                      if s == STATUS and k not in selected_set]
    return {
        "ok": not wrong_status and not non_selected_not_backlog and not extra_selected,
        "selected": selected,
        "count": len(selected),
        "wrong_status": wrong_status,
        "non_selected_not_backlog": non_selected_not_backlog,
        "extra_selected": extra_selected,
    }


def _rows_from_snapshot_file(path):
    return _snapshot_rows(path)


def selftest():
    """Hermetic: injected readers under this module's selftest token, OS temp
    roots only, no network, no acli, no writes to the scaffold root."""
    import contextlib
    import io
    import shutil
    tmp = Path(tempfile.mkdtemp(prefix="selected_set_test_"))
    saved_marker = os.environ.get(selftest_gate.ENV)
    os.environ[selftest_gate.ENV] = selftest_gate.mint()
    try:
        S = STATUS
        K1, K2, K3 = "PROJ-101", "PROJ-102", "PROJ-103"

        def rows(spec):
            return [{"key": k, "fields": {"status": {"name": s}}}
                    for k, s in spec]

        # --- digest_for: order-insensitive, covers the key set.
        assert digest_for(S, [K2, K1]) == digest_for(S, [K1, K2])
        assert digest_for(S, [K1, K2]) != digest_for(S, [K1, K3])
        assert len(digest_for(S, [K1])) == 64

        # --- from_rows: only Selected rows are kept; sorted + deduped.
        rec = from_rows(rows([(K2, S), (K1, S), (K1, S), (K2, "Backlog"),
                              (K2, "In Progress")]),
                        origin="test origin")
        assert rec["keys"] == [K1, K2] and rec["count"] == 2, rec
        assert rec["schema_version"] == 1 and rec["source"] == "jira_status"
        assert rec["status"] == S and rec["origin"] == "test origin"
        assert rec["digest"] == digest_for(S, [K1, K2])
        assert rec["resolved_at"]

        # A ticket moved to Backlog drops out; a newly Selected ticket enters.
        v1 = from_rows(rows([(K1, S), (K2, S)]))
        assert v1["keys"] == [K1, K2]
        v2 = from_rows(rows([(K1, S), (K2, "Backlog"), (K3, S)]))
        assert v2["keys"] == [K1, K3], v2
        assert v2["digest"] != v1["digest"], "digest must cover the key set"

        # A non-selected foreign key is out of scope and does not refuse.
        scoped = from_rows(rows([("OTHER-9", "Backlog"), (K1, S)]))
        assert scoped["keys"] == [K1]

        # --- from_rows refusals.
        def refuse(fn, reason):
            try:
                fn()
            except SelectedSetError as exc:
                assert exc.reason == reason, (exc.reason, reason, exc)
                return exc
            raise AssertionError(f"expected refusal {reason!r}, call succeeded")

        refuse(lambda: from_rows(rows([(K1, "Backlog"), (K2, "Backlog")])),
               "no_selected_tickets")
        refuse(lambda: from_rows([]), "no_selected_tickets")
        refuse(lambda: from_rows(rows([("PROJ-1x", S)])), "malformed_key")
        refuse(lambda: from_rows(rows([("OTHER-1", S)])), "foreign_key")
        refuse(lambda: from_rows(rows([(None, S)])), "malformed_row")
        refuse(lambda: from_rows([{"key": K1}]), "malformed_row")
        refuse(lambda: from_rows([{"key": K1, "fields": {}}]), "malformed_row")
        refuse(lambda: from_rows({"issues": []}), "rows_not_a_list")

        # --- live_rows: unwrap shapes, controlled failures.
        good = rows([(K1, S), (K2, S)])
        assert live_rows(reader=lambda: good) == good
        assert live_rows(reader=lambda: json.dumps(good)) == good
        assert live_rows(reader=lambda: {"issues": good}) == good
        assert live_rows(reader=lambda: {"values": good,
                                         "total": 2}) == good
        refuse(lambda: live_rows(reader=lambda: "not json"),
               "unparseable_output")
        refuse(lambda: live_rows(reader=lambda: {"total": 2}),
               "unexpected_shape")
        refuse(lambda: live_rows(reader=lambda: 7), "unexpected_shape")

        def boom():
            raise RuntimeError("transport down")
        refuse(lambda: live_rows(reader=boom), "read_failed")

        # The production live reader is PROJECT-SCOPED. The status name is
        # shared with other projects on this Jira site, so an unscoped
        # `status = ...` search returns foreign keys and from_rows refuses
        # them (foreign_key) -- the documented `resolve --live` would be
        # unusable. Assert the query the reader actually issues.
        class _FakeCompleted:
            def __init__(self, rc, out):
                self.returncode, self.stdout, self.stderr = rc, out, ""

        seen = {}

        def _fake_run(argv, **kwargs):
            seen["argv"] = list(argv)
            seen["kwargs"] = kwargs
            return _FakeCompleted(0, json.dumps(good))

        mod_globals = globals()
        saved_subprocess = mod_globals["subprocess"]
        mod_globals["subprocess"] = type(
            "_Sub", (), {"run": staticmethod(_fake_run)})
        try:
            raw = _default_live_reader()
        finally:
            mod_globals["subprocess"] = saved_subprocess
        assert raw == json.dumps(good), raw
        cli_argv = seen["argv"]
        assert cli_argv[:4] == ["acli", "jira", "workitem", "search"], cli_argv
        assert "--json" in cli_argv, cli_argv
        # PAGINATION: acli's default page is 30 rows; an unpaginated read
        # silently truncates a larger sprint set into a valid-but-wrong set.
        assert "--paginate" in cli_argv, cli_argv
        observed_jql = cli_argv[cli_argv.index("--jql") + 1]
        assert observed_jql == LIVE_JQL, observed_jql
        assert f"project = {PROJECT}" in observed_jql, observed_jql
        assert f'status = "{STATUS}"' in observed_jql, observed_jql
        # A mixed-project result that still slips through refuses fail-closed
        # rather than minting a set with a foreign key.
        refuse(lambda: from_rows(rows([(K1, S), ("IMD-951", S)])),
               "foreign_key")

        # Production refuses an injected reader (gate inactive).
        saved = os.environ.get(selftest_gate.ENV)
        os.environ.pop(selftest_gate.ENV, None)
        try:
            refuse(lambda: live_rows(reader=lambda: good),
                   "injected_callback_not_permitted_in_production")
        finally:
            os.environ[selftest_gate.ENV] = saved

        # --- write_set: confined writes, roundtrip via load/keys.
        out1 = tmp / "nested" / FILENAME
        w = write_set(good, out=out1, origin="snapshot test")
        assert w["keys"] == [K1, K2]
        assert load(out1)["digest"] == w["digest"]
        assert keys(out1) == [K1, K2]
        # rows=None + injected reader resolves live (selftest mode only).
        out2 = tmp / "live_via_reader.json"
        w2 = write_set(None, out=out2, reader=lambda: {"issues": good})
        assert w2["keys"] == [K1, K2] and w2["origin"] == LIVE_ORIGIN
        assert load(out2) == w2 or load(out2)["keys"] == w2["keys"]

        # Forbidden write targets refuse before writing anything.
        forbid1 = ROOT.parent / "forbidden_selected_set.json"
        refuse(lambda: write_set(good, out=forbid1), "write_root_forbidden")
        assert not forbid1.exists()
        forbid2 = tmp / "onedrive_evil" / FILENAME
        exc = refuse(lambda: write_set(good, out=forbid2),
                     "write_root_forbidden")
        assert "forbidden_path_token:onedrive" in str(exc), exc
        assert not forbid2.exists()

        # --- load refusals: tampered digest, wrong count, foreign key,
        # missing file, unsorted/duplicate keys, wrong envelope fields.
        assert refuse(lambda: load(tmp / "missing.json"), "missing_file").reason \
            == "missing_file"

        def written(mutate):
            bad = json.loads(json.dumps(w))
            mutate(bad)
            p = tmp / "mutated.json"
            p.write_text(json.dumps(bad, indent=2, sort_keys=True),
                         encoding="utf-8")
            return p

        refuse(lambda: load(written(lambda b: b.__setitem__(
            "digest", "0" * 64))), "tampered_digest")
        refuse(lambda: load(written(lambda b: b.__setitem__(
            "count", b["count"] + 1))), "wrong_count")
        refuse(lambda: load(written(lambda b: b.__setitem__(
            "keys", ["OTHER-1", K1]))), "bad_keys")
        refuse(lambda: load(written(lambda b: b.__setitem__(
            "keys", [K2, K1]))), "bad_keys")  # unsorted
        refuse(lambda: load(written(lambda b: b.__setitem__(
            "keys", [K1, K1]))), "bad_keys")  # duplicate + count mismatch
        refuse(lambda: load(written(lambda b: b.__setitem__(
            "schema_version", 2))), "bad_schema_version")
        refuse(lambda: load(written(lambda b: b.__setitem__(
            "source", "spine.json"))), "bad_source")
        refuse(lambda: load(written(lambda b: b.__setitem__(
            "status", "Backlog"))), "bad_status")
        refuse(lambda: load(written(lambda b: b.pop("resolved_at"))),
               "bad_resolved_at")
        notrec = tmp / "not_a_record.json"
        notrec.write_text("[]", encoding="utf-8")
        refuse(lambda: load(notrec), "not_a_record")
        notjson = tmp / "not_json.json"
        notjson.write_text("{oops", encoding="utf-8")
        refuse(lambda: load(notjson), "unparseable_file")
        # Invalid UTF-8 bytes refuse as unreadable_file (never a traceback).
        badutf8_set = tmp / "bad_utf8_set.json"
        badutf8_set.write_bytes(
            b'{"keys": ["PROJ-101"], "junk": "\xff\xfe\x81"}')
        refuse(lambda: load(badutf8_set), "unreadable_file")
        refuse(lambda: keys(badutf8_set), "unreadable_file")

        # --- verify_board: ok case, wrong status, non-Backlog straggler,
        # extra Selected, snapshot refusals.
        setfile = tmp / "vset.json"
        write_set(good, out=setfile, origin="verify fixture")

        okres = verify_board(rows([(K1, S), (K2, S), ("PROJ-105", "Backlog"),
                                   ("PROJ-106", "Done")]),
                             path=setfile)
        assert okres["ok"] is True and okres["count"] == 2, okres
        assert okres["selected"] == [K1, K2] and okres["extra_selected"] == []
        # Done outside the set is exempt; Backlog outside the set is fine.
        assert okres["non_selected_not_backlog"] == []

        badres = verify_board(rows([(K1, S), (K2, "In Progress"),
                                    ("PROJ-105", "Backlog"),
                                    ("PROJ-106", "In Review")]),
                              path=setfile)
        assert badres["ok"] is False, badres
        assert badres["wrong_status"] == [[K2, "In Progress"]], badres
        assert badres["non_selected_not_backlog"] == \
            [["PROJ-106", "In Review"]], badres

        stale = verify_board(rows([(K1, S), (K2, S), (K3, S)]), path=setfile)
        assert stale["ok"] is False and stale["extra_selected"] == [K3], stale

        # Parked (On Hold) outside the set is lawful board state -- the repo
        # contract's deliberate parked status -- so it does NOT fail the check.
        parked = verify_board(rows([(K1, S), (K2, S),
                                    ("PROJ-105", PARKED),
                                    ("PROJ-106", "Done")]), path=setfile)
        assert parked["ok"] is True, parked
        assert parked["non_selected_not_backlog"] == [], parked
        # ...but genuinely in-flight work outside the sprint still fails.
        inflight = verify_board(rows([(K1, S), (K2, S),
                                      ("PROJ-105", "In Progress")]),
                                path=setfile)
        assert inflight["ok"] is False, inflight
        assert inflight["non_selected_not_backlog"] == \
            [["PROJ-105", "In Progress"]], inflight

        # A set key missing from the snapshot counts as wrong status.
        gone = verify_board(rows([(K1, S)]), path=setfile)
        assert gone["ok"] is False and gone["wrong_status"] == [[K2, None]], gone

        # Snapshot may also be a file path (list / issues / values unwrap).
        snapfile = tmp / "board.json"
        snapfile.write_text(json.dumps(rows([(K1, S), (K2, S),
                                             ("PROJ-105", "Backlog")])),
                            encoding="utf-8")
        assert verify_board(snapfile, path=setfile)["ok"] is True
        wrapfile = tmp / "board_wrapped.json"
        wrapfile.write_text(json.dumps({"values": rows(
            [(K1, S), (K2, S), ("PROJ-105", "Backlog")])}),
            encoding="utf-8")
        assert verify_board(wrapfile, path=setfile)["ok"] is True

        refuse(lambda: verify_board(tmp / "no_board.json", path=setfile),
               "missing_snapshot")
        # Invalid UTF-8 in a board snapshot refuses as unreadable_snapshot.
        badutf8_snap = tmp / "bad_utf8_board.json"
        badutf8_snap.write_bytes(
            b'[{"key": "PROJ-101", "fields": '
            b'{"status": {"name": "\xff\xfe\x81"}}}]')
        refuse(lambda: verify_board(badutf8_snap, path=setfile),
               "unreadable_snapshot")
        refuse(lambda: _rows_from_snapshot_file(badutf8_snap),
               "unreadable_snapshot")
        refuse(lambda: verify_board(rows([(K1, S), (K1, "Backlog"), (K2, S)]),
                                    path=setfile),
               "conflicting_snapshot_key")
        refuse(lambda: verify_board([{"key": K1}, rows([(K2, S)])[0]],
                                    path=setfile),
               "malformed_row")

        # --- CLI surface (hermetic: temp paths only, no --live).
        def run_cli(argv):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(argv)
            return rc, buf.getvalue()

        def run_cli_full(argv):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_buf), \
                    contextlib.redirect_stderr(err_buf):
                rc = main(argv)
            return rc, out_buf.getvalue(), err_buf.getvalue()

        rc, out = run_cli(["keys", str(setfile)])
        assert rc == 0 and json.loads(out) == [K1, K2], (rc, out)
        rc, out = run_cli(["keys", str(setfile), "--format", "ruling"])
        assert rc == 0 and out.strip() == f"{K1}, {K2}", (rc, out)
        rc, out = run_cli(["resolve", "--snapshot", str(snapfile),
                           "--out", str(tmp / "cli_set.json")])
        assert rc == 0 and load(tmp / "cli_set.json")["keys"] == [K1, K2]
        rc, out = run_cli(["verify", "--snapshot", str(snapfile),
                           "--set", str(setfile)])
        assert rc == 0 and json.loads(out)["ok"] is True, (rc, out)
        badsnap = tmp / "bad_board.json"
        badsnap.write_text(json.dumps(rows([(K1, "Backlog"),
                                            ("PROJ-105", "In Review")])),
                           encoding="utf-8")
        rc, out = run_cli(["verify", "--snapshot", str(badsnap),
                           "--set", str(setfile)])
        assert rc == 1 and json.loads(out)["ok"] is False, (rc, out)
        rc, out = run_cli(["keys", str(tmp / "missing.json")])
        assert rc == 1, (rc, out)
        rc, out = run_cli(["resolve"])
        assert rc == 2, (rc, out)

        # Invalid UTF-8 through the CLI surfaces: every one refuses cleanly
        # (exit 1, refusal line on stderr, nothing on stdout, no traceback).
        rc, out, err = run_cli_full(["keys", str(badutf8_set)])
        assert rc == 1 and out == "" and err.startswith("refusal:") \
            and "unreadable_file" in err, (rc, out, err)
        assert "Traceback" not in err, err
        rc, out, err = run_cli_full(["verify", "--snapshot", str(snapfile),
                                     "--set", str(badutf8_set)])
        assert rc == 1 and out == "" and err.startswith("refusal:") \
            and "unreadable_file" in err, (rc, out, err)
        never = tmp / "never_written.json"
        rc, out, err = run_cli_full(["resolve", "--snapshot", str(badutf8_snap),
                                     "--out", str(never)])
        assert rc == 1 and out == "" and err.startswith("refusal:") \
            and "unreadable_snapshot" in err, (rc, out, err)
        assert not never.exists(), "a refused resolve must not write"
        rc, out, err = run_cli_full(["verify", "--snapshot", str(badutf8_snap),
                                     "--set", str(setfile)])
        assert rc == 1 and out == "" and err.startswith("refusal:") \
            and "unreadable_snapshot" in err, (rc, out, err)
        assert "Traceback" not in err, err

        # The verify_board.py wrapper CLI also refuses cleanly on invalid
        # UTF-8 (refusal line + exit 1, no traceback). The wrapper resolves
        # its default set via the imported `selected_set` module, which under
        # `python selected_set.py --selftest` is a second module instance
        # distinct from __main__ -- so THAT instance's ROOT is pointed at the
        # temp dir for this block to keep the wrapper's set lookup hermetic
        # (restored in finally).
        import verify_board as verify_board_mod
        import selected_set as selected_set_mod
        saved_root = selected_set_mod.ROOT
        selected_set_mod.ROOT = tmp
        try:
            write_set(good, out=tmp / FILENAME, origin="wrapper fixture")
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_buf), \
                    contextlib.redirect_stderr(err_buf):
                wrc = verify_board_mod.main(badutf8_snap)
            wout, werr = out_buf.getvalue(), err_buf.getvalue()
            assert wrc == 1 and werr.startswith("refusal:") \
                and "unreadable_snapshot" in werr, (wrc, wout, werr)
            assert "Traceback" not in wout + werr, (wout, werr)
            # Wrapper happy path is unchanged: a matching snapshot still
            # prints the presentation report and exits 0.
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_buf), \
                    contextlib.redirect_stderr(err_buf):
                wrc = verify_board_mod.main(snapfile)
            wout, werr = out_buf.getvalue(), err_buf.getvalue()
            assert wrc == 0 and "RESULT: PASS" in wout, (wrc, wout, werr)
        finally:
            selected_set_mod.ROOT = saved_root

        print("selected_set selftest: PASS")
        return 0
    finally:
        if saved_marker is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved_marker
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None):
    """CLI. `resolve --live` performs one real acli read; everything else is
    offline. Any SelectedSetError refusal exits 1 with the reason on stderr."""
    ap = argparse.ArgumentParser(
        prog="selected_set.py",
        description="The derived sprint-set authority: the tickets whose live "
                    f"Jira status is {STATUS!r} (owner directive 2026-11-10).")
    ap.add_argument("--selftest", action="store_true",
                    help="run the hermetic module selftest")
    sub = ap.add_subparsers(dest="command")
    p_resolve = sub.add_parser("resolve", help="derive and write the set")
    p_resolve.add_argument("--live", action="store_true",
                           help="read the live board via acli")
    p_resolve.add_argument("--snapshot", default=None,
                           help="derive offline from a board snapshot file")
    p_resolve.add_argument("--out", default=None,
                           help="write target (default: selected_set.json in "
                                "the scaffold root)")
    p_keys = sub.add_parser("keys", help="print the resolved key list")
    p_keys.add_argument("path", nargs="?", default=None,
                        help="selected set file (default: scaffold root)")
    p_keys.add_argument("--format", choices=["json", "ruling"], default="json",
                        help="json (default), or comma-separated bare keys for "
                             "a TICKET_KEYS ruling line")
    p_verify = sub.add_parser("verify", help="verify a board snapshot "
                                             "against the resolved set")
    p_verify.add_argument("--snapshot", required=True,
                          help="board snapshot file")
    p_verify.add_argument("--set", default=None,
                          help="selected set file (default: selected_set.json "
                               "in the scaffold root)")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    try:
        if args.command == "resolve":
            if args.live and args.snapshot:
                print("refusal: resolve takes exactly one of --live / --snapshot",
                      file=sys.stderr)
                return 2
            if args.live:
                rows = live_rows()
                origin = LIVE_ORIGIN
            elif args.snapshot:
                rows = _rows_from_snapshot_file(args.snapshot)
                origin = (f"{Path(args.snapshot).name} {SNAPSHOT_ORIGIN_SUFFIX}")
            else:
                print("refusal: resolve needs --live or --snapshot",
                      file=sys.stderr)
                return 2
            record = write_set(rows, out=args.out, origin=origin)
            print(json.dumps(record, indent=2, sort_keys=True))
            return 0
        if args.command == "keys":
            ks = keys(args.path)
            print(", ".join(ks) if args.format == "ruling" else json.dumps(ks))
            return 0
        if args.command == "verify":
            result = verify_board(args.snapshot, path=args.set)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["ok"] else 1
    except SelectedSetError as exc:
        print(f"refusal: {exc}", file=sys.stderr)
        return 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
