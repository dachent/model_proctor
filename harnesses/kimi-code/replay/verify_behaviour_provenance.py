#!/usr/bin/env python3
"""Recompute every behaviour fixture's provenance from the archive (S-FX).

Two questions, both answered from the archive itself and neither from the corpus:

1. **Does each row still describe the bytes it names?** For every event the
   script re-reads `[offset, offset+length)` from the archive file, hashes it,
   and compares against the row's `sha256`. Then it re-projects the record
   through the same `behaviour_projection.project_record` the extractor used and
   compares every enumerated field (claim, cites, tool, target, ok, reason, ref,
   order-sensitive flags). A label the archive no longer supports is a failure,
   not a warning.
2. **Does each row carry only provenance and shape?** The content deny list is
   re-applied, so a hand-edited row that smuggled text in fails here even if the
   schema were loosened.

Runs where the archive is: the corpus is public, the archive is not. In CI the
same code path runs against a synthetic archive (`tests/test_behaviour_provenance`).

    python verify_behaviour_provenance.py --archive-root <dir> --id-map <map.json> \\
        [--corpus-dir behaviour] [--json <record.json>]

Exit 0 = every row recomputed and matched; exit 1 = a named row did not.

Python 3.10, standard library only.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

import behaviour_projection as bp
import extract_behaviour_corpus as extract
import kimi_wire_projection as kw
import replay_driver

_COMPARE_KEYS = ("type", "role", "claim", "cites", "question", "provider_limit",
                 "tool", "target", "repeat_of_previous", "same_target_as_previous",
                 "kind", "ok", "reason", "ref", "pre_tokens", "post_tokens",
                 "preserved_rows", "prevented", "has_output", "hook_count")


class Mismatch(Exception):
    pass


def _read_span(path, offset, length):
    with path.open("rb") as handle:
        handle.seek(offset)
        return handle.read(length)


def _series(path, family="claude"):
    entries = []
    offset = 0
    try:
        with path.open("rb") as handle:
            for line_no, raw in enumerate(handle):
                entries.append((line_no + 1, offset, raw,
                                json.loads(raw.decode("utf-8"))))
                offset += len(raw)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise Mismatch(f"archive file {path.name} is not readable as records: {exc}") from exc
    return extract.project_file(entries, family)


def verify_case(case_path, roots, id_map, series_cache):
    case = replay_driver.load_case(case_path)
    problems = []
    consumed = {}
    for index, event in enumerate(case["events"]):
        source = event["source"]
        file_id = source["file"]
        if file_id not in id_map:
            problems.append((index, f"unknown file id {file_id!r}"))
            continue
        spec = id_map[file_id]
        path = Path(roots[spec.get("root", "new")]) / spec["path"]
        if file_id not in series_cache:
            if not path.is_file():
                problems.append((index, f"archive file missing for {file_id!r}"))
                continue
            try:
                series_cache[file_id] = _series(path, spec.get("family", "claude"))
            except Mismatch as exc:
                problems.append((index, str(exc)))
                continue
        span = _read_span(path, source["offset"], source["length"])
        digest = hashlib.sha256(span).hexdigest()
        if digest != source["sha256"]:
            problems.append((index, f"sha256 {digest[:12]} != {source['sha256'][:12]}"))
            continue
        try:
            record = json.loads(span.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            problems.append((index, f"span is not a JSON record: {exc}"))
            continue
        emitted = [entry for entry in series_cache[file_id]
                   if entry["offset"] == source["offset"]]
        if not emitted:
            problems.append((index, "offset is not a projected row: a preserved copy "
                                    "or a deduplicated repeat"))
            continue
        if spec.get("family", "claude") == "claude":
            projected = bp.project_record(record, _prior_calls(
                series_cache[file_id], source["offset"]))
        else:
            # A wire row can depend on its context (an abort knows whether its
            # prompt had opened a turn), so the series re-projection is the
            # reference: it was built from the source in this run.
            projected = [entry["row"] for entry in emitted]
        match = None
        for candidate in projected:
            body = {k: candidate[k] for k in _COMPARE_KEYS if k in candidate}
            if all(event.get(k) == v for k, v in body.items()) \
                    and event.get("type") == candidate["type"]:
                match = candidate
                break
        if match is None:
            problems.append((index, "projection drifted: projected fields do not "
                                    "match the committed row"))
            continue
        for key in _COMPARE_KEYS:
            if key in match and event.get(key) != match[key]:
                problems.append((index, f"{key} {event.get(key)!r} != {match[key]!r}"))
        for key in extract.CONTENT_KEYS:
            if key in event:
                problems.append((index, f"content field {key!r} present"))
        consumed.setdefault(file_id, set()).add((source["offset"], event["type"]))
    return case, problems


def _prior_calls(series, offset):
    calls = []
    for entry in series:
        if entry["offset"] >= offset:
            break
        if entry["row"]["type"] == "tool_call":
            calls.append(entry["row"])
    return calls


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--archive-root", default=None,
                        help="root key 'old': the earlier session archive")
    parser.add_argument("--sources-root", default=None,
                        help="root key 'new': the frozen sources folder")
    parser.add_argument("--sums", action="append", default=None,
                        help="SHA256SUMS file (repeatable); required when the id map "
                             "names frozen sources")
    parser.add_argument("--id-map", required=True)
    parser.add_argument("--corpus-dir", default=str(Path(__file__).resolve().parent
                                                   / "behaviour"))
    parser.add_argument("--json", default=None,
                        help="write the per-case result record here")
    args = parser.parse_args(argv)

    id_map = json.loads(Path(args.id_map).read_text(encoding="utf-8"))
    roots = {}
    if args.archive_root:
        roots["old"] = Path(args.archive_root)
    if args.sources_root:
        roots["new"] = Path(args.sources_root)
    uses_frozen = any(spec.get("root", "new") == "new" for spec in id_map.values())
    if uses_frozen and not args.sums:
        raise SystemExit("--sums is required when the id map names frozen sources")
    checked, unlisted = (extract.check_sums(args.sums, roots, id_map) if args.sums
                         else (0, sorted(id_map)))
    print(f"sums: {checked} source file(s) verified against SHA256SUMS"
          + (f"; not listed: {', '.join(unlisted)}" if unlisted else ""))
    cache = {}
    record = {"rows": 0, "cases": 0, "failures": []}
    for case_path in sorted(Path(args.corpus_dir).glob("*.json")):
        case, problems = verify_case(case_path, roots, id_map, cache)
        record["cases"] += 1
        record["rows"] += len(case["events"])
        if problems:
            for index, detail in problems:
                record["failures"].append({"case": case["case_id"], "row": index,
                                           "detail": detail})
                print(f"FAIL {case['case_id']} row {index}: {detail}")
        else:
            print(f"ok   {case['case_id']} ({len(case['events'])} rows)")
    print(f"cases: {record['cases']}  rows: {record['rows']}  "
          f"failures: {len(record['failures'])}")
    if args.json:
        Path(args.json).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                                   encoding="utf-8", newline="\n")
    return 1 if record["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
