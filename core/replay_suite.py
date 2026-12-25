#!/usr/bin/env python3
"""Incremental replay-suite runner (plan 4.3 S11-inc, R7).

One runner over the repo's replay corpora, in two file formats:

* a **case** (`.json`) -- the schema `harnesses/kimi-code/replay/replay_schema.py`
  validates, loaded through the shipped entry point `replay_driver.load_case`
  (the incident corpus and the S-FX behaviour corpus);
* a **fixture** (`.jsonl`) -- the extract format of `evidence/replay/` (R1, R3,
  R4, R12): a `_meta` line, then rows with a byte offset, a host epoch stamp and
  a type. The expected verdict and the stamp it must precede are not in the
  fixture (they are the rule's acceptance text), so they come from an
  `expectations.json` beside the corpus. A fixture with no expectation is
  NOT_MEASURED and names the step that builds its rule -- never a pass.

Incremental: `changed` is the list of paths a push touched; a case is selected
when its own file changed or when the detector module changed (then every case
that detector judges runs again). A selection of zero cases is reported as
`no_cases_selected` and the run is INCOMPLETE: a run that ran nothing is not a
pass. A missing corpus root, an empty corpus, an unreadable case and a line that
is not JSON each raise or fail, and every one of them is named in the report.

A manifest (`--manifest-out`) records every case with its file hash, its row
count and its status, and never a row's text: the fixtures stay where they are.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import sweeper

#: The step that builds each fixture family's rule (4.3 row, R24): the runner
#: loads and reports these fixtures now, and the verdicts are shown by these
#: steps. A family with no expectation here is a report, never a pass.
OWNER_STEPS = {"R1": "S2", "R3": "S6", "R4": "S7a", "R12": "S7a"}

#: Not a corpus file: the sidecar the fixture expectations live in.
SKIP_NAMES = frozenset(("expectations.json",))

PASS, FAIL, NOT_MEASURED = "pass", "fail", "not_measured"

#: The four output files a run writes beside its arm (`replay/r1.json` ...).
OUTPUT_SCHEMA = "bvh.replay.output/1"
OUTPUT_VERDICTS = ("PASS", "FAIL")
GOOD, BAD, UNUSABLE = "PASS", "FAIL", "UNUSABLE"
CASE_REQUIRED = ("case_id", "path", "family", "status", "rows", "sha256",
                 "owner_step", "detail")


def judge_output(data) -> str:
    """What one output file's bytes are worth: GOOD, BAD or UNUSABLE.

    One pure function, asked by everything that reads these files, so the gate,
    the store and the Done can never disagree about one file:

    * GOOD -- the exact schema, the verdict PASS, and every case of it whole;
    * BAD -- the exact schema and the verdict FAIL;
    * UNUSABLE -- anything else: empty, half-written, not an object, another
      schema, a verdict that is not one of the two (INCOMPLETE, not_measured, a
      word nobody knows), a case that is not an object or misses a field, counts
      that are not an object.
    """
    if isinstance(data, (bytes, bytearray)):
        if not bytes(data).strip():
            return UNUSABLE
        try:
            data = json.loads(bytes(data).decode("utf-8-sig"))
        except (UnicodeError, ValueError):
            return UNUSABLE
    if not isinstance(data, dict) or data.get("schema") != OUTPUT_SCHEMA:
        return UNUSABLE
    verdict = data.get("verdict")
    if verdict not in OUTPUT_VERDICTS:
        return UNUSABLE
    if not isinstance(data.get("counts"), dict):
        return UNUSABLE
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        return UNUSABLE
    for case in cases:
        if not isinstance(case, dict):
            return UNUSABLE
        if any(name not in case for name in CASE_REQUIRED):
            return UNUSABLE
        if case["status"] not in (PASS, FAIL, NOT_MEASURED):
            return UNUSABLE
    if verdict == "FAIL":
        return BAD
    return GOOD


#: The one directory the four replay outputs live in (the manifest's paths).
REPLAY_DIR = "replay"


def is_replay_output(path) -> bool:
    """Is this manifest path one of the replay outputs, and not a plain output?

    A sprint names outputs of its own -- a plot, a table -- beside the four replay
    documents, and the compare judges those with its own rule. Only a path under
    `replay/` is a replay output, and a spelling trick never makes one plain: the
    separators are normalised (a backslash is a slash), `.` and empty parts are
    dropped, `..` is resolved, and the first part is compared without case.
    """
    if not isinstance(path, str) or not path.strip():
        return False
    parts = []
    for part in path.strip().replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return bool(parts) and parts[0].lower() == REPLAY_DIR


def output_states(folder, outputs) -> dict:
    """{path: GOOD|BAD|UNUSABLE} for the manifest's outputs under one folder."""
    states = {}
    for path in outputs or ():
        target = Path(folder or "") / path
        try:
            states[path] = judge_output(target.read_bytes())
        except OSError:
            states[path] = UNUSABLE
    return states


class ReplaySuiteRefused(RuntimeError):
    """A run the runner refuses; `code` names the rule."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class Entry:
    case_id: str
    path: Path
    family: str
    status: str = ""
    detail: str = ""
    rows: int = 0
    sha256: str = ""
    owner_step: Optional[str] = None
    quiet: bool = False


@dataclass
class Report:
    corpus_root: Path
    detector: str
    selection: str
    entries: List[Entry] = field(default_factory=list)
    changed: Sequence[str] = ()
    quiet: int = 0                 # cases that must stay quiet (clean twins)
    deleted: List[str] = field(default_factory=list)

    @property
    def selected(self) -> List[Entry]:
        return list(self.entries)

    @property
    def counts(self) -> Dict[str, int]:
        out = {PASS: 0, FAIL: 0, NOT_MEASURED: 0}
        for entry in self.entries:
            out[entry.status] += 1
        return out

    @property
    def verdict(self) -> str:
        counts = self.counts
        if counts[FAIL] or self.deleted:
            return "FAIL"
        if counts[NOT_MEASURED] or self.selection == "no_cases_selected":
            return "INCOMPLETE"
        if not self.entries or not self.quiet:
            return "INCOMPLETE"
        return "PASS"

    def summary(self) -> str:
        counts = self.counts
        head = ("%s: %d passed, %d failed, %d not measured (%s)"
                % (self.verdict, counts[PASS], counts[FAIL], counts[NOT_MEASURED],
                   self.selection))
        if self.selection == "no_cases_selected":
            head += "\nno case was selected by the changed paths: a run that ran " \
                    "nothing is not a pass"
        if self.entries and not self.quiet:
            head += ("\nno clean twin in this selection: a detector that fires "
                     "on everything can not be told from one that works")
        for path in self.deleted:
            head += ("\nthe changed set names %s, which the corpus no longer "
                     "holds: a deleted case is not silently dropped" % path)
        lines = [head]
        for entry in self.entries:
            if entry.status != PASS:
                owner = f" (rule built by {entry.owner_step})" if entry.owner_step else ""
                lines.append(f"  {entry.case_id} [{entry.family}] "
                             f"{entry.status}{owner}: {entry.detail}")
        return "\n".join(lines)

    def manifest(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "corpus_root": str(self.corpus_root),
            "detector": self.detector,
            "selection": self.selection,
            "changed": list(self.changed),
            "verdict": self.verdict,
            "counts": self.counts,
            "quiet_cases": self.quiet,
            "deleted_cases": list(self.deleted),
            "cases": [{
                "case_id": entry.case_id,
                "family": entry.family,
                "path": str(entry.path.relative_to(self.corpus_root))
                if self.corpus_root in entry.path.parents else entry.path.name,
                "status": entry.status,
                "rows": entry.rows,
                "sha256": entry.sha256,
                "owner_step": entry.owner_step,
                "detail": entry.detail,
            } for entry in self.entries],
        }


def _reparse_component(path: Path) -> Optional[Path]:
    """The first reparse point on the way to `path`, itself included.

    A case reached through a junction is a case of another tree, and measuring
    one measures the other; the runner stops at the first one (the shipped test
    in `core/sweeper.py` answers for a junction, which `os.path.islink` does not).
    """
    for item in [path] + list(path.parents):
        if sweeper.is_reparse_point(item):
            return item
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def family_of(path: Path) -> str:
    """`R12-unadmitted-dispatch.jsonl` -> `R12`; a case file -> its case id."""
    name = path.name
    if name.startswith("R"):
        head = name.split("-", 1)[0]
        if head[1:].isdigit():
            return head
    return ""


def _replay_module():
    """The shipped entry point, imported from the replay harness (one parser)."""
    replay = Path(__file__).resolve().parents[1] / "harnesses" / "kimi-code" / "replay"
    if not (replay / "replay_driver.py").is_file():
        raise ReplaySuiteRefused("entry_point_missing", str(replay))
    if str(replay) not in sys.path:
        sys.path.insert(0, str(replay))
    import replay_driver  # noqa: E402
    return replay_driver


def _normalise(paths: Iterable[str], base: Optional[str]) -> set:
    out = set()
    for raw in paths:
        text = str(raw)
        if base and not os.path.isabs(text):
            text = os.path.join(base, text)
        out.add(os.path.normcase(os.path.abspath(text)))
    return out


def discover(root: Path) -> List[Path]:
    """Every corpus file under `root` (subdirectories included), in name order."""
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name in SKIP_NAMES or path.name.startswith("."):
            continue
        if path.suffix.lower() in (".json", ".jsonl"):
            files.append(path)
    return files


def load_expectations(source) -> Dict[str, Dict[str, Any]]:
    """The fixture expectations: {stem or family: {verdict, must_precede_time_ms}}."""
    if source is None:
        return {}
    if isinstance(source, dict):
        data = source
    else:
        path = Path(source)
        if not path.is_file():
            raise ReplaySuiteRefused("expectations_missing", str(path))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReplaySuiteRefused("expectations_unreadable",
                                     f"{path}: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise ReplaySuiteRefused("expectations_unreadable", "not an object")
    out = {}
    for key, value in data.items():
        if not isinstance(value, dict) or "verdict" not in value:
            raise ReplaySuiteRefused("expectations_invalid",
                                     f"{key}: needs a verdict (null for a clean "                                     f"twin)")
        stamp = value.get("must_precede_time_ms")
        if stamp is not None and (isinstance(stamp, bool)
                                  or not isinstance(stamp, (int, float))):
            raise ReplaySuiteRefused("expectations_invalid",
                                     f"{key}: must_precede_time_ms is not a number")
        out[key] = {"verdict": value["verdict"],
                    "must_precede_time_ms": stamp}
    return out


def _read_fixture(path: Path) -> Tuple[List[Dict[str, Any]], int]:
    """The rows of an extract fixture, with the host stamp mapped to `t_ms`."""
    rows: List[Dict[str, Any]] = []
    meta_seen = False
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ReplaySuiteRefused("fixture_unreadable",
                                 f"{path.name}: {type(exc).__name__}") from None
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise ReplaySuiteRefused(
                "fixture_row", f"{path.name}[{number}]: not JSON") from None
        if not isinstance(row, dict):
            raise ReplaySuiteRefused("fixture_row",
                                     f"{path.name}[{number}]: not an object")
        if not meta_seen:
            if "_meta" not in row:
                raise ReplaySuiteRefused(
                    "fixture_row",
                    f"{path.name}[{number}]: the first line must be the _meta row")
            meta_seen = True
            continue
        stamp = row.get("time_ms")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
            raise ReplaySuiteRefused(
                "fixture_row", f"{path.name}[{number}]: no numeric time_ms")
        if not isinstance(row.get("type"), str) or not row["type"]:
            raise ReplaySuiteRefused("fixture_row",
                                     f"{path.name}[{number}]: no type")
        event = {key: value for key, value in row.items() if key != "_meta"}
        event["t_ms"] = stamp
        for dropped in ("offset", "time_ms"):
            event.pop(dropped, None)
        rows.append(event)
    if not meta_seen:
        raise ReplaySuiteRefused("fixture_row", f"{path.name}: empty fixture")
    return rows, len(rows)


def _check_detector_result(result) -> Dict[str, Any]:
    if not isinstance(result, dict):
        raise ReplaySuiteRefused("detector_result",
                                 f"a detector must return an object, not "
                                 f"{type(result).__name__}")
    return result


def sidecars_for(path: Path) -> Dict[str, Dict[str, Any]]:
    """The sidecars a fixture is judged with: {name: the document}.

    A recording carries no ready list, no cap and no ledger; the rule that reads
    one reads it from a sidecar beside the corpus, matched by the sidecar's own
    `fixture` field and never by position. The bytes are read once and hashed, so
    the document a detector is given is the document whose digest the output
    names. A sidecar that is unreadable, or of another shape, refuses.
    """
    folder = Path(path).parent.parent / "sidecars"
    out: Dict[str, Dict[str, Any]] = {}
    if not folder.is_dir():
        return out
    for candidate in sorted(folder.glob("*.json")):
        try:
            raw = candidate.read_bytes()
        except OSError as exc:
            raise ReplaySuiteRefused("sidecar_unreadable",
                                     "%s: %s" % (candidate, type(exc).__name__))
        try:
            document = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeError, ValueError):
            raise ReplaySuiteRefused("sidecar_invalid",
                                     "%s: not JSON" % candidate)
        if not isinstance(document, dict):
            raise ReplaySuiteRefused("sidecar_invalid",
                                     "%s: not an object" % candidate)
        if document.get("fixture") != Path(path).stem:
            continue
        out[candidate.name] = document
    return out


def _run_fixture(rows: List[Dict[str, Any]], decide: Callable,
                 sidecars=None) -> Tuple[bool, str]:
    """Run the fixture's rows; the first named verdict must precede the stamp."""
    seen: List[Dict[str, Any]] = []
    first = None
    for event in rows:
        seen.append(event)
        window = {"dispatch": {}, "events": list(seen),
                  "now_ms": event["t_ms"], "now_s": None,
                  "sidecars": dict(sidecars or {})}
        decision = _check_detector_result(decide(window))
        if first is None and decision.get("verdict"):
            first = (decision["verdict"], event["t_ms"], len(seen) - 1)
    return True, first if first else None


def _fixture_expectation(stem: str, family: str, expectations: Dict[str, Dict[str, Any]]):
    for key in (stem, family):
        if key in expectations:
            return expectations[key]
    return None


def _load_case(path: Path, replay_driver):
    return replay_driver.load_case(path)


def load_detector(spec: str, dirs: Sequence[str] = ()) -> Callable:
    """`module:function`, imported from `dirs` (the label is the spec)."""
    if not spec or ":" not in spec:
        raise ReplaySuiteRefused("detector_missing",
                                 f"{spec!r}: expected module:function")
    module_name, _, attribute = spec.partition(":")
    for directory in dirs:
        if directory and directory not in sys.path:
            sys.path.insert(0, directory)
    try:
        module = __import__(module_name)
    except Exception:  # noqa: BLE001 - any import failure is the same refusal
        raise ReplaySuiteRefused("detector_missing", module_name) from None
    function = getattr(module, attribute, None)
    if not callable(function):
        raise ReplaySuiteRefused("detector_missing", f"{spec}: not callable")
    return function


def _entry_from_error(path: Path, family: str, code: str, detail: str,
                      sha: str = "") -> Entry:
    return Entry(case_id=path.stem, path=path, family=family or path.stem,
                 status=FAIL, detail=f"{code}: {detail}",
                 sha256=sha or _safe_sha(path))


def _safe_sha(path: Path) -> str:
    try:
        return _sha256(path)
    except OSError:
        return ""


def run_suite(root, decide: Callable, *, changed: Optional[Sequence[str]] = None,
              detector_path: Optional[str] = None,
              detector_label: str = "decide",
              expectations=None, families: Optional[Sequence[str]] = None,
              manifest_out=None, base_dir: Optional[str] = None) -> Report:
    """Run the corpus at `root` with `decide`; the report names every case."""
    root = Path(root)
    if not root.exists():
        raise ReplaySuiteRefused("corpus_missing", str(root))
    if not root.is_dir():
        raise ReplaySuiteRefused("corpus_missing", f"{root} is not a directory")
    files = discover(root)
    if not files:
        raise ReplaySuiteRefused("corpus_empty",
                                 f"{root}: no case or fixture file")
    if expectations is None:
        sidecar = root / "expectations.json"
        expectations = sidecar if sidecar.is_file() else {}
    expectations = load_expectations(expectations)

    replay_driver = _replay_module()
    wanted = _normalise(changed, base_dir) if changed is not None else None
    detector_norm = (os.path.normcase(os.path.abspath(detector_path))
                     if detector_path else None)
    sidecar = root / "expectations.json"
    sidecar_norm = os.path.normcase(os.path.abspath(str(sidecar)))
    selection = "all" if wanted is None else "changed"
    if detector_norm and wanted and detector_norm in wanted:
        wanted = None  # the detector moved: every case it judges runs again
        selection = "detector_changed"
    elif wanted and sidecar_norm in wanted:
        wanted = None  # the expectations moved: every fixture is judged again
        selection = "expectations_changed"

    report = Report(corpus_root=root, detector=detector_label,
                    selection=selection, changed=list(changed or ()))
    for path in files:
        family = family_of(path)
        if families and family not in families:
            continue
        if wanted is not None:
            path_norm = os.path.normcase(os.path.abspath(str(path)))
            if path_norm not in wanted:
                continue
        report.entries.append(
            _run_one(path, family, decide, replay_driver, expectations))

    report.quiet = sum(1 for entry in report.entries if entry.quiet)
    if selection != "all" and not report.entries:
        report.selection = "no_cases_selected"
    if changed is not None:
        root_norm = os.path.normcase(os.path.abspath(str(root)))
        for raw in changed:
            text = str(raw)
            if base_dir and not os.path.isabs(text):
                text = os.path.join(base_dir, text)
            name = os.path.basename(text)
            absolute = os.path.normcase(os.path.abspath(text))
            if not absolute.startswith(root_norm) or name == "expectations.json":
                continue
            if name.endswith((".json", ".jsonl")) and not os.path.exists(text):
                report.deleted.append(name)

    if manifest_out is not None:
        target = Path(manifest_out)
        if target.is_dir() or not target.parent.exists():
            raise ReplaySuiteRefused("manifest_unwritable", str(target))
        payload = json.dumps(report.manifest(), indent=2, sort_keys=True)
        handle, temp_name = tempfile.mkstemp(prefix=".manifest-", dir=str(target.parent))
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload + "\n")
            os.replace(temp_name, target)
        except OSError as exc:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise ReplaySuiteRefused("manifest_unwritable",
                                     f"{target}: {type(exc).__name__}") from None
    return report


def _run_one(path: Path, family: str, decide: Callable, replay_driver,
             expectations: Dict[str, Dict[str, Any]]) -> Entry:
    sha = _safe_sha(path)
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        return Entry(case_id=path.stem, path=path, family=family or path.stem,
                     status=FAIL,
                     detail=f"reparse_point: {component} is a junction; a case "
                            f"reached through one is another tree's case",
                     sha256=sha)
    if path.suffix.lower() == ".jsonl":
        try:
            rows, count = _read_fixture(path)
        except ReplaySuiteRefused as exc:
            return Entry(case_id=path.stem, path=path,
                         family=family or path.stem, status=FAIL,
                         detail=f"{exc.code}: {exc.detail}", sha256=sha,
                         owner_step=OWNER_STEPS.get(family))
        expectation = _fixture_expectation(path.stem, family, expectations)
        try:
            sidecars = sidecars_for(path)
        except ReplaySuiteRefused as exc:
            return Entry(case_id=path.stem, path=path,
                         family=family or path.stem, status=FAIL,
                         detail=f"{exc.code}: {exc.detail}", sha256=sha,
                         owner_step=OWNER_STEPS.get(family))
        if expectation is not None and expectation.get("verdict") is None:
            try:
                _, first = _run_fixture(rows, decide, sidecars)
            except ReplaySuiteRefused as exc:
                return Entry(case_id=path.stem, path=path,
                             family=family or path.stem, status=FAIL,
                             detail=f"{exc.code}: {exc.detail}", rows=count,
                             sha256=sha, owner_step=OWNER_STEPS.get(family),
                             quiet=True)
            except Exception as exc:  # noqa: BLE001 - a detector's own failure
                return Entry(case_id=path.stem, path=path,
                             family=family or path.stem, status=FAIL,
                             detail=f"detector_error: {type(exc).__name__}: {exc}",
                             rows=count, sha256=sha,
                             owner_step=OWNER_STEPS.get(family), quiet=True)
            if first is not None:
                return Entry(case_id=path.stem, path=path,
                             family=family or path.stem, status=FAIL,
                             detail="a clean twin raised %r at %s"
                                    % (first[0], first[1]), rows=count,
                             sha256=sha, owner_step=OWNER_STEPS.get(family),
                             quiet=True)
            return Entry(case_id=path.stem, path=path,
                         family=family or path.stem, status=PASS, rows=count,
                         sha256=sha, owner_step=OWNER_STEPS.get(family),
                         quiet=True)
        if expectation is not None and expectation.get("must_precede_time_ms") is None:
            return Entry(case_id=path.stem, path=path,
                         family=family or path.stem, status=NOT_MEASURED,
                         detail="the fixture's expectation names no stamp to "
                                "precede: the verdict's place in time is not "
                                "measured",
                         rows=count, sha256=sha,
                         owner_step=OWNER_STEPS.get(family))
        if expectation is None:
            return Entry(case_id=path.stem, path=path,
                         family=family or path.stem, status=NOT_MEASURED,
                         detail="the fixture has no expected verdict and stamp: "
                                "the rule's acceptance text is not recorded beside "
                                "this corpus",
                         rows=count, sha256=sha,
                         owner_step=OWNER_STEPS.get(family))
        try:
            _, first = _run_fixture(rows, decide, sidecars)
        except ReplaySuiteRefused as exc:
            return Entry(case_id=path.stem, path=path,
                         family=family or path.stem, status=FAIL,
                         detail=f"{exc.code}: {exc.detail}", rows=count,
                         sha256=sha, owner_step=OWNER_STEPS.get(family))
        except Exception as exc:  # noqa: BLE001 - a detector's own failure
            return Entry(case_id=path.stem, path=path,
                         family=family or path.stem, status=FAIL,
                         detail=f"detector_error: {type(exc).__name__}: {exc}",
                         rows=count, sha256=sha, owner_step=OWNER_STEPS.get(family))
        return _judge_fixture(path, family, count, sha, first, expectation)

    try:
        case = _load_case(path, replay_driver)
        expect = case.get("expect") or {}
        quiet = (expect.get("verdict") is None if case.get("class") ==
                 "harness_session_behaviour" else expect.get("kill") is False)
    except Exception as exc:  # noqa: BLE001 - a schema error is a named failure
        return _entry_from_error(path, family,
                                 "case_schema" if hasattr(exc, "field")
                                 else "case_unreadable",
                                 f"{type(exc).__name__}: {exc}", sha)
    try:
        result = replay_driver.run_case(case, decide)
        replay_driver.check_expectations(case, result)
    except replay_driver.ExpectationFailure as exc:
        return Entry(case_id=case["case_id"], path=path, family=family or case["class"],
                     status=FAIL, detail=str(exc), rows=len(case["events"]),
                     sha256=sha, quiet=quiet)
    except ReplaySuiteRefused as exc:
        return Entry(case_id=case["case_id"], path=path, family=family or case["class"],
                     status=FAIL, detail=f"{exc.code}: {exc.detail}",
                     rows=len(case["events"]), sha256=sha)
    except Exception as exc:  # noqa: BLE001 - depth of a detector's failure
        return Entry(case_id=path.stem, path=path, family=family or path.stem,
                     status=FAIL, detail=f"detector_error: {type(exc).__name__}: {exc}",
                     rows=0, sha256=sha)
    return Entry(case_id=case["case_id"], path=path,
                 family=family or case["class"], status=PASS,
                 rows=len(case["events"]), sha256=sha, quiet=quiet)


def _judge_fixture(path: Path, family: str, count: int, sha: str,
                   first, expectation: Dict[str, Any]) -> Entry:
    expected = expectation["verdict"]
    stamp = expectation.get("must_precede_time_ms")
    base = Entry(case_id=path.stem, path=path, family=family or path.stem,
                 rows=count, sha256=sha, owner_step=OWNER_STEPS.get(family))
    if first is None:
        base.status = FAIL
        base.detail = f"no verdict fired; the fixture names {expected!r}"
        return base
    verdict, at_ms, index = first
    if verdict != expected:
        base.status = FAIL
        base.detail = f"first verdict {verdict!r} at row {index}, expected {expected!r}"
        return base
    if stamp is not None and at_ms >= stamp:
        base.status = FAIL
        base.detail = (f"{verdict!r} raised at {at_ms}, after the stamp "
                       f"{stamp} it must precede")
        return base
    base.status = PASS
    return base


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", required=True,
                        help="a corpus directory (case files, fixture files)")
    parser.add_argument("--detector", required=True, help="module:function")
    parser.add_argument("--detector-dir", action="append", default=[],
                        help="a directory the detector module is imported from")
    parser.add_argument("--detector-path",
                        help="the detector module's file, so a change to it "
                             "re-runs every case it judges")
    parser.add_argument("--changed-file", help="a newline-separated list of paths")
    parser.add_argument("--changed", action="append", default=[],
                        help="one changed path (repeatable)")
    parser.add_argument("--families", action="append", default=[],
                        help="only these fixture families (R1, R3, R4, R12)")
    parser.add_argument("--expectations", help="the fixture expectations sidecar")
    parser.add_argument("--manifest-out", help="write the run manifest here")
    args = parser.parse_args(argv)

    changed = list(args.changed) if (args.changed or args.changed_file) else None
    if args.changed_file:
        try:
            with open(args.changed_file, encoding="utf-8") as handle:
                changed = (changed or []) + [line.strip() for line in handle
                                             if line.strip()]
        except OSError as exc:
            print(f"corpus_unreadable: {args.changed_file}: {exc}", file=sys.stderr)
            return 2
    try:
        decide = load_detector(args.detector, args.detector_dir)
        report = run_suite(args.corpus, decide, changed=changed,
                           detector_path=args.detector_path,
                           detector_label=args.detector, expectations=args.expectations,
                           families=args.families or None,
                           manifest_out=args.manifest_out)
    except ReplaySuiteRefused as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2
    print(report.summary())
    return 0 if report.verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
