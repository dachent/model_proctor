#!/usr/bin/env python3
"""replay_outputs -- the four replay outputs one arm's run folder carries.

`docs/ab/manifest.json` names four output paths, `replay/r1.json` ...
`replay/r12.json`, relative to an arm's outputs folder, and AB-1 R17 wants one
result per replay fixture beside the suites. This is their producer: it runs
`core.replay_suite` once per family over the corpus in
`packages/arguspilot/replay_corpus/fixtures` and writes one file per family.

What one file says (schema `bvh.replay.output/1`):

* the corpus digest, so two arms' files can be told apart from a corpus that
  moved under them;
* every case of the family with its status and the step that owns its rule;
* never a row's text: the corpus stays where it is (plan line 417).

A family **without a detector** is `not_measured` and names the step that builds
its rule (`replay_suite.OWNER_STEPS`). It is never written as a pass: a rule
nobody built has not been measured, and the run report's `outputs` folder says
so out loud instead of going quiet.

Writing is all-or-nothing where it can be: every family is judged and every file
is built before the first one lands, so a run that refuses leaves no half-written
file behind.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/replay_outputs.py produce \\
      --corpus packages/arguspilot/replay_corpus/fixtures --out <arm outputs> \\
      [--detector R3=module:function]... [--detector-dir <dir>]       [--expectations <sidecar>] [--family R3]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve()
REPO_ROOT = _HERE.parents[2]
if str(REPO_ROOT / "core") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "core"))

import replay_suite  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "p06-corpus-missing",
    "p06-outputs-unwritable",
)

SCHEMA = "bvh.replay.output/1"
DEFAULT_CORPUS = REPO_ROOT / "packages" / "arguspilot" / "replay_corpus" / "fixtures"
#: The manifest's four output paths, one per family (docs/ab/manifest.json).
OUTPUT_PATHS = {"R1": "replay/r1.json", "R3": "replay/r3.json",
                "R4": "replay/r4.json", "R12": "replay/r12.json"}
FAMILIES = tuple(OUTPUT_PATHS)
PASS, FAIL, NOT_MEASURED = replay_suite.PASS, replay_suite.FAIL, replay_suite.NOT_MEASURED
VERDICTS = {PASS: "PASS", FAIL: "FAIL"}


class OutputsRefused(RuntimeError):
    """A run this producer refuses; `code` names the rule."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def corpus_digest(corpus: Path) -> str:
    """One digest over the corpus: every file's name and bytes, in name order."""
    digest = hashlib.sha256()
    try:
        files = sorted(path for path in Path(corpus).rglob("*") if path.is_file())
    except OSError as exc:
        raise OutputsRefused("corpus_unreadable",
                             f"{corpus}: {type(exc).__name__}") from None
    if not files:
        raise OutputsRefused("corpus_empty", f"{corpus}: no file")
    for path in files:
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise OutputsRefused("corpus_unreadable",
                                 f"{path}: {type(exc).__name__}") from None
        digest.update(path.relative_to(corpus).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def families_of(corpus: Path) -> dict:
    """{family: [case file]} as the runner itself names them."""
    found = {}
    for path in replay_suite.discover(Path(corpus)):
        family = replay_suite.family_of(path)
        if family:
            found.setdefault(family, []).append(path)
    return found


def sidecars_of(corpus: Path) -> dict:
    """{family: [(name, sha256)]} for the sidecars beside the corpus root.

    The recordings carry no ready list, no cap and no ledger, so a rule that reads
    one reads it from a sidecar that says it is an assumption and not a record of
    that day. The file's digest goes into the output, so a verdict that leaned on
    a sidecar can name the exact file it leaned on.
    """
    folder = Path(corpus).parent / "sidecars"
    out: dict = {}
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except (OSError, UnicodeError, ValueError) as exc:
            raise OutputsRefused("sidecar_unreadable",
                                 "%s: %s" % (path, type(exc).__name__)) from None
        if not isinstance(data, dict) or not isinstance(data.get("family"), str):
            raise OutputsRefused("sidecar_invalid",
                                 "%s: no family in the file" % path)
        out.setdefault(data["family"], []).append(
            {"name": path.name, "sha256": digest,
             "fixture": data.get("fixture"),
             "assumption": data.get("assumption") is True})
    return out


def _document(family: str, digest: str, detail: dict) -> dict:
    """One family's file. The verdict is the runner's, whole: no second judge."""
    cases = detail["cases"]
    if detail.get("detector") is None:
        verdict = NOT_MEASURED
        counts = {PASS: 0, FAIL: 0, NOT_MEASURED: len(cases)}
    else:
        verdict = detail["verdict"]
        counts = dict(detail.get("counts") or {})
    document = {
        "schema": SCHEMA,
        "family": family,
        "path": OUTPUT_PATHS[family],
        "run_id": detail.get("run_id", ""),
        "corpus_sha256": digest,
        "verdict": verdict,
        "owner_step": replay_suite.OWNER_STEPS.get(family),
        "detector": detail.get("detector"),
        "reason": detail.get("reason", ""),
        "counts": counts,
        "quiet_cases": detail.get("quiet_cases", 0),
        "cases": cases,
        "sidecars": list(detail.get("sidecars") or ()),
    }
    if detail.get("expectations_sha256"):
        document["expectations_sha256"] = detail["expectations_sha256"]
    return document


def _rows_of(path: Path) -> int:
    """How many rows a fixture holds, its `_meta` line not counted."""
    try:
        lines = [line for line in path.read_text(encoding="utf-8-sig").splitlines()
                 if line.strip()]
    except (OSError, UnicodeError):
        return 0
    return max(len(lines) - 1, 0)


def _sha_of(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _case_row(entry) -> dict:
    """One judged case: what it is and how it went, never what it said."""
    return {"case_id": entry.case_id, "path": entry.path.name,
            "family": entry.family, "status": entry.status, "rows": entry.rows,
            "sha256": entry.sha256, "owner_step": entry.owner_step,
            "detail": entry.detail}


def _judge(family: str, corpus: Path, decide, label: str, expectations) -> dict:
    """One family through the runner; its verdict is taken whole, never re-judged."""
    report = replay_suite.run_suite(corpus, decide, detector_label=label,
                                    families=[family], expectations=expectations)
    return {"detector": label, "verdict": report.verdict,
            "counts": dict(report.counts), "quiet_cases": report.quiet,
            "selection": report.selection, "summary": report.summary(),
            "cases": [_case_row(entry) for entry in report.entries]}


def produce(corpus, out, detectors=None, expectations=None,
            families=None, detector_dirs=()) -> list:
    """Judge each family and write its file into `out`; return the documents."""
    run_id = uuid.uuid4().hex[:16]
    corpus = Path(corpus)
    if not corpus.is_dir():
        raise OutputsRefused("corpus_missing", str(corpus))
    wanted = list(families or FAMILIES)
    for family in wanted:
        if family not in OUTPUT_PATHS:
            raise OutputsRefused("family_unknown",
                                 f"{family}: not one of {', '.join(FAMILIES)}")
    digest = corpus_digest(corpus)
    present = families_of(corpus)
    sidecars = sidecars_of(corpus)
    for family in wanted:
        if family not in present:
            raise OutputsRefused("family_missing",
                                 f"{family}: the corpus holds no fixture of it")
    if expectations is None:
        sidecar = corpus / "expectations.json"
        expectations = sidecar if sidecar.is_file() else {}
    expectations_sha = ""
    if isinstance(expectations, (str, os.PathLike)):
        try:
            expectations_sha = hashlib.sha256(
                Path(expectations).read_bytes()).hexdigest()
        except OSError as exc:
            raise OutputsRefused("expectations_unreadable",
                                 "%s: %s" % (expectations,
                                             type(exc).__name__)) from None
    detectors = dict(detectors or {})
    unknown = sorted(set(detectors) - set(wanted))
    if unknown:
        raise OutputsRefused("detector_unknown",
                             "%s: not one of the families this run judges (%s)"
                             % (", ".join(unknown), ", ".join(wanted)))

    # One run is one result: the folder this run writes is cleared first, so a
    # file of an earlier run can never be read as this one's -- not after a
    # refusal either. The new folder is built whole beside it and put in place.
    out = Path(out)
    _clear_replay(out)

    # phase one: every family judged, every file built. A refusal here leaves
    # nothing behind.
    documents = []
    for family in wanted:
        label = detectors.get(family)
        if label is None:
            detail = {
                "detector": None,
                "reason": "no detector for this family: its rule is built by %s"
                          % replay_suite.OWNER_STEPS.get(family, "no step"),
                "cases": [],
            }
            for path in present[family]:
                detail["cases"].append({
                    "case_id": path.stem, "path": path.name, "family": family,
                    "status": NOT_MEASURED, "rows": _rows_of(path),
                    "sha256": _sha_of(path),
                    "owner_step": replay_suite.OWNER_STEPS.get(family),
                    "detail": detail["reason"]})
        else:
            try:
                decide = replay_suite.load_detector(label, detector_dirs)
            except replay_suite.ReplaySuiteRefused as exc:
                raise OutputsRefused("detector_missing",
                                     f"{family}: {exc.detail}") from None
            try:
                detail = _judge(family, corpus, decide, label, expectations)
            except replay_suite.ReplaySuiteRefused as exc:
                raise OutputsRefused(exc.code, exc.detail) from None
            except SystemExit as exc:
                detail = _ended(family, present[family], label, exc)
            detail["expectations_sha256"] = expectations_sha
        detail["sidecars"] = sidecars.get(family, [])
        detail["run_id"] = run_id
        documents.append(_document(family, digest, detail))

    # phase two: write them. Every file is complete before the first lands.
    _write_documents(out, documents, run_id)
    return documents


def _clear_replay(out: Path) -> None:
    """Take the folder of an earlier run away, whole, before this run writes."""
    folder = out / "replay"
    if not folder.exists():
        return
    try:
        if folder.is_dir():
            shutil.rmtree(folder)
        else:
            folder.unlink()
    except OSError as exc:
        raise OutputsRefused("outputs_unwritable",
                             "%s: %s" % (folder, type(exc).__name__)) from None


def _write_documents(out: Path, documents, run_id: str) -> None:
    """Build the whole folder beside the old one, then put it in place at once."""
    folder = Path(out) / "replay"
    staged = Path(out) / (".replay-" + run_id)
    try:
        staged.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise OutputsRefused("outputs_unwritable",
                             f"{staged}: {type(exc).__name__}") from None
    try:
        for document in documents:
            target = staged / Path(document["path"]).name
            with open(target, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(document, stream, indent=2, sort_keys=True)
                stream.write("\n")
        os.replace(staged, folder)
    except OSError as exc:
        shutil.rmtree(staged, ignore_errors=True)
        raise OutputsRefused("outputs_unwritable",
                             f"{folder}: {type(exc).__name__}") from None


def _ended(family: str, paths, label: str, exc) -> dict:
    """A detector that ended the process is that family's FAIL, not the run's."""
    reason = ("the detector %s ended the run (%s); a case it can not finish is a "
              "FAIL of that case" % (label, type(exc).__name__))
    cases = [{"case_id": path.stem, "path": path.name, "family": family,
              "status": FAIL, "rows": _rows_of(path), "sha256": _sha_of(path),
              "owner_step": replay_suite.OWNER_STEPS.get(family),
              "detail": reason} for path in paths]
    return {"detector": label, "verdict": "FAIL",
            "counts": {PASS: 0, FAIL: len(cases), NOT_MEASURED: 0},
            "quiet_cases": 0, "selection": "all", "summary": reason,
            "cases": cases}


def exit_code(documents) -> int:
    """0 when every file is a pass or says nothing was measured, 1 otherwise.

    A file that says FAIL or INCOMPLETE names work a family's rule did not do, and
    the step's command line has to show it: a green job beside a red family is
    how a sprint's A/B comes to look measured when it is not.
    """
    for document in documents:
        if document["verdict"] in ("FAIL", "INCOMPLETE"):
            return 1
    return 0


def summary(documents) -> dict:
    return {document["family"]: {"verdict": document["verdict"],
                                 "cases": document["counts"],
                                 "path": document["path"],
                                 "step": document["owner_step"]}
            for document in documents}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("produce", help="write the four replay outputs")
    one.add_argument("--corpus", default=None,
                     help="the fixture corpus (default: the shipped one)")
    one.add_argument("--out", required=True,
                     help="the arm's outputs folder (replay/ goes under it)")
    one.add_argument("--detector", action="append", default=[],
                     metavar="FAMILY=module:function",
                     help="the detector of one family (repeatable)")
    one.add_argument("--detector-dir", action="append", default=[],
                     help="a directory a detector module is imported from")
    one.add_argument("--expectations", default=None,
                     help="the expectations sidecar (default: the corpus's own)")
    one.add_argument("--family", action="append", default=[],
                     help="only these families (repeatable)")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    detectors = {}
    for spec in args.detector:
        family, _, label = spec.partition("=")
        if not label or ":" not in label:
            print(json.dumps({"refused": "argument_invalid", "code":
                              "argument_invalid",
                              "detail": "--detector takes FAMILY=module:function"},
                             indent=2))
            return 2
        detectors[family.strip()] = label.strip()
    try:
        documents = produce(args.corpus or DEFAULT_CORPUS, args.out,
                            detectors=detectors, expectations=args.expectations,
                            families=args.family or None,
                            detector_dirs=args.detector_dir)
    except OutputsRefused as exc:
        print(json.dumps({"refused": exc.code, "code": exc.code,
                          "detail": exc.detail}, indent=2))
        return 2
    print(json.dumps(summary(documents), indent=2, sort_keys=True))
    return exit_code(documents)


if __name__ == "__main__":
    sys.exit(main())
