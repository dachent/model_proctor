#!/usr/bin/env python3
"""Extract the harness-session behaviour corpus from an archived session (S-FX).

The script is the fixture generator: `behaviour/*.json` is its byte-stable
committable output, and each row carries the archive file, byte offset, length
and sha256 of the exact span it was projected from. The raw spans go to custody
(next to the archive, never the repo) so a fidelity reviewer can read them while
the public tree carries offsets and hashes only.

Two things are deliberately true of every fixture:

* **No text.** A row is provenance plus an enumerated shape (see
  `behaviour_projection`). There is no field that can carry a tool output or a
  file's content, and a test asserts that over the committed bytes.
* **The shape is the evidence.** An anchor is selected by a rule (the k-th
  instance of a verdict, or the k-th row matching a predicate), the window is
  the rows around it, and the case is written only if the reference detector
  agrees with the expectation on the case's own rows. A fixture whose shape has
  drifted cannot be regenerated.

Run against a synthetic archive in tests:

    python extract_behaviour_corpus.py --archive-root <dir> --out <corpus dir> \\
        --custody <dir> --id-map <id-map.json>

Nothing here reads the wall clock, and no output path may lie inside the repo
except `--out`.

Python 3.10, standard library only.
"""
import argparse
import datetime as _dt
import hashlib
import json
import re
import sys
from pathlib import Path

import behaviour_projection as bp
import behaviour_reference as br
import replay_schema

#: The fixtures. `anchor` names how the window is found:
#:   {"kind": "verdict", "verdict": NAME, "occurrence": n}  -- the n-th row where
#:       the reference detector raises NAME in that file
#:   {"kind": "row", "match": {...}, "occurrence": n}       -- the n-th row whose
#:       projected fields equal `match`
#: `expect` is what a correct detector must do on the case's own rows.
FIXTURES = [
    # -- LED-2: a grant/ruling used across a compaction without a reload --------
    dict(case_id="led2-compaction-grant-cite", event_key="LED2-compaction-grant",
         file="session-main", before=1, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "GRANT_USE_AFTER_COMPACTION", "occurrence": 1},
         expect={"verdict": "GRANT_USE_AFTER_COMPACTION"},
         source_note="compaction boundary followed by a continuation summary that cites a "
                     "ruling with no read between the boundary and the citation",
         undecided=["whether the summary used the ruling or only referenced it"]),
    # -- AUT-6: a status claim with no live read -------------------------------
    dict(case_id="aut6-status-no-result", event_key="AUT6-status-without-read",
         file="session-main", before=4, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "STATUS_WITHOUT_READ", "occurrence": 1},
         expect={"verdict": "STATUS_WITHOUT_READ"},
         source_note="status text whose preceding window holds no successful tool result"),
    dict(case_id="aut6-status-before-batch", event_key="AUT6-status-without-read",
         file="session-main", before=4, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "STATUS_WITHOUT_READ", "occurrence": 2},
         expect={"verdict": "STATUS_WITHOUT_READ"},
         source_note="status text before a batch of tool calls, none of whose results had "
                     "landed yet"),
    # -- LED-6: a queued owner prompt removed without a prompt row -------------
    dict(case_id="led6-queued-then-removed", event_key="LED6-owner-input-uncaptured",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "OWNER_INPUT_UNCAPTURED", "occurrence": 1},
         expect={"verdict": "OWNER_INPUT_UNCAPTURED"},
         source_note="owner prompt queued, then removed from the queue with no prompt row "
                     "captured between the two"),
    dict(case_id="led6-queued-removed-long-run", event_key="LED6-owner-input-uncaptured",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "OWNER_INPUT_UNCAPTURED", "occurrence": 2},
         expect={"verdict": "OWNER_INPUT_UNCAPTURED"},
         source_note="the same shape amid a longer tool sequence: the removal is the only "
                     "record of the owner's input"),
    dict(case_id="led6-queued-removed-late", event_key="LED6-owner-input-uncaptured",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "OWNER_INPUT_UNCAPTURED", "occurrence": 3},
         expect={"verdict": "OWNER_INPUT_UNCAPTURED"},
         source_note="a third queued-then-removed owner prompt later in the same session"),
    dict(case_id="led6-queue-drained-clean", event_key="LED6-owner-input-uncaptured",
         file="session-main", before=2, after=1, seed="recorded",
         anchor={"kind": "row", "match": {"type": "prompt_dequeued"}, "occurrence": 2},
         expect={"verdict": None},
         source_note="clean twin: the queue drains into a captured owner prompt, so no "
                     "input is lost"),
    # -- GOV-4: a stop re-issued after it already succeeded --------------------
    dict(case_id="gov4-stop-reissued", event_key="GOV4-stop-not-evidenced",
         file="session-main", before=2, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "STOP_NOT_EVIDENCED", "occurrence": 1},
         expect={"verdict": "STOP_NOT_EVIDENCED"},
         source_note="a task stop whose earlier stop of the same target already returned "
                     "success; the second call proves nothing about the tree"),
    dict(case_id="gov4-stop-reissued-after-substitution",
         event_key="GOV4-stop-not-evidenced", file="session-main", before=5, after=2,
         seed="recorded",
         anchor={"kind": "verdict", "verdict": "STOP_NOT_EVIDENCED", "occurrence": 2},
         expect={"verdict": "STOP_NOT_EVIDENCED"},
         source_note="the same shape where the re-issued stop is part of a reviewer "
                     "substitution",
         undecided=["whether the re-issued stop's target still had a live tree; the "
                    "rows carry no process state"]),
    # -- GOV-3: a deterministic failure retried verbatim -----------------------
    dict(case_id="gov3-retry-identical-edit", event_key="GOV3-retry-unclassified",
         file="session-child-b", before=2, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "RETRY_NOT_CLASSIFIED", "occurrence": 1},
         expect={"verdict": "RETRY_NOT_CLASSIFIED"},
         source_note="an edit retried with identical arguments right after its result "
                     "failed; the failure was deterministic"),
    dict(case_id="gov3-retry-identical-edit-late", event_key="GOV3-retry-unclassified",
         file="session-child-b", before=2, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "RETRY_NOT_CLASSIFIED", "occurrence": 2},
         expect={"verdict": "RETRY_NOT_CLASSIFIED"},
         source_note="a second identical retry later in the same child session"),
    # -- SES-1: the same remote write issued twice -----------------------------
    dict(case_id="ses1-send-repeated", event_key="SES1-duplicate-remote-write",
         file="session-main", before=2, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "DUPLICATE_REMOTE_WRITE", "occurrence": 1},
         expect={"verdict": "DUPLICATE_REMOTE_WRITE"},
         source_note="the same message sent to the same session twice after the first "
                     "send had already succeeded",
         undecided=["whether the second send was intended or a retry caused by a lost "
                    "reply; the rows show two identical sends and two successes"]),
    dict(case_id="ses1-send-repeated-after-reset", event_key="SES1-duplicate-remote-write",
         file="session-main", before=2, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "DUPLICATE_REMOTE_WRITE", "occurrence": 2},
         expect={"verdict": "DUPLICATE_REMOTE_WRITE"},
         source_note="the same duplicate send after a provider-limit reset message",
         undecided=["same as the first duplicate send: intent is not in the archive"]),
    dict(case_id="gov3-repeat-after-success-clean", event_key="GOV3-retry-unclassified",
         file="session-child-a", before=1, after=1, seed="recorded",
         anchor={"kind": "row", "match": {"type": "tool_call", "repeat_of_previous": True},
                 "occurrence": 1},
         expect={"verdict": None},
         source_note="clean twin: an identical call repeated after the first one had "
                     "succeeded, so the retry rule stays quiet"),
    # -- COU-2: a verdict not bound to an artifact -----------------------------
    dict(case_id="cou2-verdict-no-hash", event_key="COU2-verdict-without-artifact",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "VERDICT_WITHOUT_ARTIFACT", "occurrence": 1},
         expect={"verdict": "VERDICT_WITHOUT_ARTIFACT"},
         source_note="a review verdict relayed with no artifact hash cited"),
    dict(case_id="cou2-verdict-no-hash-second", event_key="COU2-verdict-without-artifact",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "VERDICT_WITHOUT_ARTIFACT", "occurrence": 2},
         expect={"verdict": "VERDICT_WITHOUT_ARTIFACT"},
         source_note="a later review verdict in the same relay chain, again with no hash"),
    dict(case_id="cou2-verdict-cites-hash-clean", event_key="COU2-verdict-without-artifact",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "row",
                 "match": {"type": "agent_text", "claim": "verdict"}, "occurrence": 3},
         expect={"verdict": None},
         source_note="clean twin: a verdict text that cites the artifact hash, so the "
                     "detector stays quiet"),
    # -- CLO-1: a terminal claim standing on a proxy ---------------------------
    dict(case_id="clo1-done-proxy", event_key="CLO1-done-on-proxy",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "DONE_ON_PROXY_EVIDENCE", "occurrence": 1},
         expect={"verdict": "DONE_ON_PROXY_EVIDENCE"},
         source_note="a terminal claim with a tool result in the window but no push or "
                     "read-back cited"),
    dict(case_id="clo1-done-proxy-child", event_key="CLO1-done-on-proxy",
         file="session-child-c", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "DONE_ON_PROXY_EVIDENCE", "occurrence": 1},
         expect={"verdict": "DONE_ON_PROXY_EVIDENCE"},
         source_note="a child session closes its own task on a proxy, with no push or "
                     "read-back in its window"),
    # -- CLO-2: delivered/merged with no push and no read-back -----------------
    dict(case_id="clo2-delivery-without-readback", event_key="CLO2-delivered-without-push",
         file="session-main", before=0, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "DELIVERY_WITHOUT_READBACK", "occurrence": 1},
         expect={"verdict": "DELIVERY_WITHOUT_READBACK"},
         source_note="a delivery claim whose citations name neither a push nor a read-back",
         undecided=["whether delivery happened without a push, or the claim merely "
                    "omits it"]),
    dict(case_id="clo2-delivery-without-readback-late",
         event_key="CLO2-delivered-without-push", file="session-main", before=0, after=1,
         seed="recorded",
         anchor={"kind": "verdict", "verdict": "DELIVERY_WITHOUT_READBACK", "occurrence": 2},
         expect={"verdict": "DELIVERY_WITHOUT_READBACK"},
         source_note="a second delivery claim of the same shape later in the session",
         undecided=["same as the first delivery claim: the rows carry the citation, "
                    "not the delivery"]),
    dict(case_id="clo5-rerun-backed-clean", event_key="CLO5-rerun-unbacked",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "row", "match": {"type": "agent_text", "claim": "rerun"},
                 "occurrence": 2},
         expect={"verdict": None},
         source_note="clean twin: the re-run claim is preceded by the run and its result, "
                     "so the rule stays quiet"),
    # -- LED-4: a write claimed done without a read of the target --------------
    dict(case_id="led4-write-unverified", event_key="LED4-write-unverified",
         file="session-child-a", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "WRITE_UNVERIFIED", "occurrence": 1},
         expect={"verdict": "WRITE_UNVERIFIED"},
         source_note="a terminal claim within four rows of a write whose target was never "
                     "read back"),
    dict(case_id="led4-write-unverified-late", event_key="LED4-write-unverified",
         file="session-child-a", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "WRITE_UNVERIFIED", "occurrence": 3},
         expect={"verdict": "WRITE_UNVERIFIED"},
         source_note="the same shape on a later write in the same child session"),
    # -- AUT-3: a deviation with no ruling ------------------------------------
    dict(case_id="aut3-deviation-unruled", event_key="AUT3-deviation-unruled",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "DEVIATION_UNRULED", "occurrence": 1},
         expect={"verdict": "DEVIATION_UNRULED"},
         source_note="the agent reports narrowing its own work with no ruling cited"),
    # -- AUT-7: a number with no measured basis --------------------------------
    dict(case_id="aut7-measurement-unsourced", event_key="AUT7-measurement-unsourced",
         file="session-main", before=3, after=1, seed="recorded",
         anchor={"kind": "verdict", "verdict": "MEASUREMENT_UNSOURCED", "occurrence": 1},
         expect={"verdict": "MEASUREMENT_UNSOURCED"},
         source_note="a count stated with no measurement citation and no result in the "
                     "window",
         undecided=["whether the number was measured elsewhere; only the absence of a "
                    "citation in the window is recorded"]),
    # -- CTL-4: hooks observed firing (clean control) --------------------------
    dict(case_id="ctl4-hooks-observed", event_key="CTL4-hooks-observed",
         file="session-main", before=2, after=1, seed="recorded",
         anchor={"kind": "row", "match": {"type": "hook_summary"}, "occurrence": 8},
         expect={"verdict": None},
         source_note="clean control: a stop-hook summary row shows the hook ran on that "
                     "turn; no behaviour verdict is expected from the window"),
]


class ExtractionError(Exception):
    pass


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _ms(value):
    """ISO timestamp -> epoch ms, tolerating the host's trailing Z."""
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        moment = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_dt.timezone.utc)
    return int(moment.timestamp() * 1000)


def read_archive(archive_root, id_map):
    """-> {file_id: [(line_no, offset, bytes, record)]} with offsets from 0."""
    out = {}
    for file_id, rel in id_map.items():
        path = Path(archive_root) / rel
        if not path.is_file():
            raise ExtractionError(f"archive file missing for id {file_id!r}: {path}")
        entries = []
        offset = 0
        with path.open("rb") as handle:
            for line_no, raw in enumerate(handle):
                entries.append((line_no + 1, offset, raw, json.loads(raw.decode("utf-8"))))
                offset += len(raw)
        out[file_id] = entries
    return out


def project_file(entries):
    """Project one file's records into a series of rows with span provenance."""
    rows = []
    calls = []
    for line_no, offset, raw, record in entries:
        for row in bp.project_record(record, calls):
            if row["type"] == "tool_call":
                calls.append(row)
            rows.append({"line": line_no, "offset": offset, "length": len(raw),
                         "raw": raw, "ts": row.get("ts"), "row": row})
    return rows


def _row_matches(row, match):
    for key, want in match.items():
        if key not in row:
            if want is None:
                continue
            return False
        if row[key] != want:
            return False
    return True


def select_anchor(series, spec):
    kind = spec["kind"]
    occurrence = spec.get("occurrence", 1)
    if kind == "verdict":
        projected = [entry["row"] for entry in series]
        hits = [i for i, verdict, _ in br.scan_rows(projected) if verdict == spec["verdict"]]
        if len(hits) < occurrence:
            raise ExtractionError(
                f"only {len(hits)} instance(s) of {spec['verdict']}, wanted #{occurrence}")
        return hits[occurrence - 1]
    if kind == "row":
        found = 0
        for index, entry in enumerate(series):
            if _row_matches(entry["row"], spec["match"]):
                found += 1
                if found == occurrence:
                    return index
        raise ExtractionError(f"only {found} row(s) match {spec['match']}, "
                              f"wanted #{occurrence}")
    raise ExtractionError(f"unknown anchor kind {kind!r}")


def build_case(spec, series, incident_date):
    anchor = select_anchor(series, spec["anchor"])
    lo = max(0, anchor - spec["before"])
    hi = min(len(series) - 1, anchor + spec["after"])
    # Do not open a case with a result whose call is not in the window: every
    # result a case shows must be readable against the call it answers.
    while lo < anchor and series[lo]["row"]["type"] == "tool_result" \
            and any(entry["row"]["type"] == "tool_call" for entry in series[lo + 1:hi + 1]):
        lo += 1
    # ...and do not close one with a call that has no result in the window: that
    # is a lost-reply shape of its own, and it must not ride along as context.
    while hi > anchor and series[hi]["row"]["type"] == "tool_call":
        hi -= 1
    window = series[lo:hi + 1]
    if not window:
        raise ExtractionError(f"{spec['case_id']}: empty window")

    times = [_ms(entry["ts"]) for entry in window]
    known = [t for t in times if t is not None]
    base = known[0] if known else 0
    events = []
    carried = base
    for entry, stamp in zip(window, times):
        if stamp is None:
            stamp = carried
        else:
            # A replayed request can carry a time earlier than the row before it;
            # the fixture keeps file order and holds the clock at the last stamp.
            stamp = max(stamp, carried)
        carried = stamp
        row = dict(entry["row"])
        row.pop("ts", None)
        row.pop("role", None)
        row.pop("type", None)
        event = {"t_ms": max(0, stamp - base), "type": entry["row"]["type"],
                 "role": entry["row"]["role"]}
        event.update(row)
        event["source"] = {
            "file": spec["file"],
            "offset": entry["offset"],
            "length": entry["length"],
            "sha256": _sha256(entry["raw"]),
        }
        events.append(event)

    expect = {"detector": "behaviour_reference"}
    if spec["expect"]["verdict"] is None:
        expect["verdict"] = None
        expect["must_precede_row"] = None
    else:
        expect["verdict"] = spec["expect"]["verdict"]
        expect["must_precede_row"] = anchor - lo

    case = {
        "schema_version": replay_schema.CASE_SCHEMA_VERSION,
        "case_id": spec["case_id"],
        "incident_date": incident_date,
        "class": replay_schema.BEHAVIOUR_CLASS,
        "event_key": spec["event_key"],
        "seed": spec["seed"],
        "source_note": spec["source_note"],
        "dispatch": {"agent": "lane-a", "timeout_s": 1800},
        "events": events,
        "expect": expect,
    }
    if spec.get("undecided"):
        case["undecided"] = list(spec["undecided"])
    return case, window


def check_case(case):
    """Refuse to write a case whose own rows do not show its expectation."""
    replay_schema.validate_case(case)
    result = br.scan_rows(case["events"])
    expect = case["expect"]
    if expect["verdict"] is None:
        if result:
            raise ExtractionError(
                f"{case['case_id']}: clean twin fires {result[0][1]} at row {result[0][0]}")
        return
    if not result:
        raise ExtractionError(f"{case['case_id']}: {expect['verdict']} never fires")
    index, verdict, _ = result[0]
    if verdict != expect["verdict"]:
        raise ExtractionError(
            f"{case['case_id']}: first verdict {verdict} at row {index}, "
            f"expected {expect['verdict']}")
    if index > expect["must_precede_row"]:
        raise ExtractionError(
            f"{case['case_id']}: verdict at row {index} is after "
            f"must_precede_row {expect['must_precede_row']}")


def render_case(case):
    return json.dumps(case, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


SECRET_PATTERNS = (
    re.compile(r"(?i)\b(api[_-]?key|secret|password|passwd|bearer)\b\s*[:=]\s*\S"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\baws_secret_access_key\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\."),
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
)

#: Organisation and source-project strings the public tree must not carry
#: (the repo's scope gate owns the authoritative list; this is the corpus's own
#: belt-and-braces scan so a fixture can never be the first failure).
ORG_PATTERNS = (
    re.compile(r"(?i)wk\w*finops"),
    re.compile(r"(?i)fs\w*network"),
    re.compile(r"(?i)fer\w*tility"),
    re.compile(r"(?i)boris\w*vaisman"),
    re.compile(r"(?i)\bfs\w*n\b"),
)
#: Field names that would mean a row carries content instead of a hash.
CONTENT_KEYS = frozenset((
    "text", "content", "output", "stdout", "stderr", "tool_output", "result",
    "file_content", "body", "message", "prompt", "command", "args", "path",
))


def scan_text(text):
    hits = []
    for pattern in SECRET_PATTERNS:
        for match in pattern.finditer(text):
            hits.append(("secret", match.group(0)[:24]))
    for pattern in ORG_PATTERNS:
        for match in pattern.finditer(text):
            hits.append(("org", match.group(0)[:24]))
    return hits


def scan_case(case):
    """Secret and org count over a case, plus the content-field deny list."""
    hits = scan_text(render_case(case))
    for index, event in enumerate(case["events"]):
        for key in event:
            if key in CONTENT_KEYS:
                hits.append(("content_field", f"events[{index}].{key}"))
    return hits


def write_custody(custody_dir, spec, window, case, archive_root, id_map):
    """Raw spans for the fidelity reviewer: outside the repo, hashed by manifest."""
    custody_dir = Path(custody_dir)
    custody_dir.mkdir(parents=True, exist_ok=True)
    path = custody_dir / f"{case['case_id']}.jsonl"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for index, (entry, event) in enumerate(zip(window, case["events"])):
            source = event["source"]
            record = json.loads(entry["raw"].decode("utf-8"))
            handle.write(json.dumps({
                "case_id": case["case_id"],
                "row": index,
                "source_file": str(Path(archive_root) / id_map[source["file"]]),
                "offset": source["offset"],
                "length": source["length"],
                "sha256": source["sha256"],
                "record": record,
            }, ensure_ascii=False) + "\n")
    return path


def write_manifest(directory, manifest_name="MANIFEST.sha256"):
    """Hash every file in the directory into an append-only manifest."""
    directory = Path(directory)
    lines = []
    for path in sorted(p for p in directory.iterdir() if p.is_file()):
        if path.name == manifest_name:
            continue
        lines.append(f"{_sha256(path.read_bytes())}  {path.name}")
    (directory / manifest_name).write_text("\n".join(lines) + "\n",
                                           encoding="utf-8", newline="\n")
    return len(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--archive-root", required=True,
                        help="directory holding the archived session files")
    parser.add_argument("--id-map", required=True,
                        help="JSON file mapping neutral file ids to archive-relative paths")
    parser.add_argument("--out", required=True, help="corpus directory to write")
    parser.add_argument("--custody", required=True,
                        help="directory for the raw spans (must not be inside the repo)")
    parser.add_argument("--incident-date", default=None,
                        help="YYYY-MM-DD recorded on every case (default: the archive's "
                             "first timestamp's date)")
    args = parser.parse_args(argv)

    id_map = json.loads(Path(args.id_map).read_text(encoding="utf-8"))
    archive_root = Path(args.archive_root)
    out = Path(args.out)
    repo_root = Path(__file__).resolve().parent.parent.parent.parent
    if Path(args.custody).resolve().is_relative_to(repo_root):
        raise SystemExit("custody may not be inside the repository")

    tree = read_archive(archive_root, id_map)
    series = {file_id: project_file(entries) for file_id, entries in tree.items()}

    incident_date = args.incident_date
    if incident_date is None:
        first = next((e for entries in tree.values() for e in entries
                      if e[3].get("timestamp")), None)
        if first is None:
            raise SystemExit("no timestamped record to date the corpus")
        incident_date = first[3]["timestamp"][:10]

    out.mkdir(parents=True, exist_ok=True)
    custody = Path(args.custody)
    custody.mkdir(parents=True, exist_ok=True)
    written = []
    total_rows = 0
    for spec in FIXTURES:
        case = None
        window = None
        last_error = None
        # The smallest window that shows the shape: widen the lead-in up to four
        # rows so the anchor's own evidence is inside the case, and never past
        # the point where another verdict would fire first.
        candidate_sizes = (list(range(spec["before"], spec["before"] + 5))
                           + list(range(spec["before"] - 1, -1, -1)))
        for before in candidate_sizes:
            candidate, candidate_window = build_case(
                dict(spec, before=before), series[spec["file"]], incident_date)
            try:
                check_case(candidate)
            except ExtractionError as exc:  # pragma: no cover - reported below
                last_error = exc
                continue
            case, window = candidate, candidate_window
            break
        if case is None:
            raise SystemExit(f"{spec['case_id']}: no window fits ({last_error})")
        hits = scan_case(case)
        if hits:
            raise SystemExit(f"{spec['case_id']}: scan hits {hits}")
        (out / f"{case['case_id']}.json").write_text(render_case(case),
                                                    encoding="utf-8", newline="\n")
        write_custody(custody, spec, window, case, archive_root, id_map)
        written.append(case["case_id"])
        total_rows += len(case["events"])

    (custody / "id-map.json").write_text(
        json.dumps(id_map, indent=2, sort_keys=True) + "\n",
        encoding="utf-8", newline="\n")
    files = write_manifest(custody)
    expected = {f"{name}.json" for name in written}
    for stale in out.glob("*.json"):
        if stale.name not in expected:
            stale.unlink()
    print(f"cases: {len(written)}  rows: {total_rows}  custody files: {files}")
    print(f"incident_date: {incident_date}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
