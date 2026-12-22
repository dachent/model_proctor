#!/usr/bin/env python3
"""gate_base — the one input reader every gate uses (CTL-2; 5 #20, 5.1 Neon row).

Lesson #20: gates fail open on an empty or unreadable input (P2-27, ~19 h of a
false ALL CLEAR). The rule this module implements is narrow and total:

  * a **found** input that cannot be read fails, with a count;
  * an input that is **missing** and required fails;
  * an input that is **empty** (zero bytes, or whitespace only for a JSON kind)
    fails — it is never "an empty document";
  * a file whose bytes cannot be decoded fails as unreadable, not as empty;
  * an input of the wrong **shape** (a JSON array where an object is required)
    fails, so a caller cannot index a list as a mapping;
  * a path at or past `MAX_PATH` on Windows without the `\\\\?\\` prefix fails
    before any I/O, and the prefix is accepted (plan 4.3 S4: "`\\\\?\\` long
    paths"); a prefixed *relative* path fails too;
  * **one readable file among unreadable ones fails**, and the failure carries
    the counts found / read / failed — the Neon R24 row's case.

Every result is one row, so a report names each input and each code. `require()`
raises `InputRefused` with the counts attached; a gate that ignores the counts
still cannot read a value that was never read (`value()` raises for a row with a
code), which is the point: the failure cannot be silently skipped.

Every gate in this build reads its inputs through here — the control registry,
the seed runner, the rule register, the quarantine history and the calibration
records. A caller with its own `open()` is the failure this file exists to stop.

Stdlib only, Python 3.10.

CLI:
  python core/gate_base.py --input rules=docs/controls/rule-register.json --kind rules=json-object
  python core/gate_base.py --check-path <path>
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-2-input-empty",
    "ctl-2-input-missing",
    "ctl-2-input-unreadable",
    "ctl-2-input-shape",
    "ctl-2-long-path",
    "ctl-2-one-readable-among-unreadable",
)

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Windows refuses a path at or past this length unless it carries the prefix.
MAX_PATH = 260
LONG_PREFIX = "\\\\?\\"

KINDS = ("bytes", "json", "json-object", "json-array")

# Every refusal code this module can produce, so a caller can assert one.
CODES = (
    "input_long_path",
    "input_long_path_relative",
    "input_missing",
    "input_not_a_file",
    "input_unreadable",
    "input_empty",
    "input_shape",
    "input_duplicate_name",
    "input_unknown_kind",
    "inputs_incomplete",
    "inputs_none",
)


class InputRefused(RuntimeError):
    """An input the gate refuses to read; the counts are always attached."""

    def __init__(self, code, detail=None, counts=None, name=None):
        self.code = code
        self.detail = detail or ""
        self.counts = dict(counts or {})
        self.name = name
        parts = [code]
        if name:
            parts.append(f"input {name!r}")
        if self.counts:
            parts.append("found {found}, read {read}, failed {failed}".format(
                **{k: self.counts.get(k, 0) for k in ("found", "read", "failed")}))
        if detail:
            parts.append(detail)
        super().__init__(": ".join(parts))


@dataclass(frozen=True)
class Source:
    """One named input a gate wants to read."""

    name: str
    path: str
    required: bool = True
    kind: str = "bytes"


@dataclass(frozen=True)
class Result:
    """One input's outcome; `code` is None only when it was read whole."""

    name: str
    path: str
    found: bool = False
    read_bytes: int = 0
    required: bool = True
    code: str = None
    detail: str = ""
    payload: object = field(default=None, repr=False, compare=False)

    @property
    def ok(self):
        return self.code is None


def check_path(path, is_windows=None):
    """The path rule alone: a code, or None. No I/O, so it works on a ghost."""
    if is_windows is None:
        is_windows = os.name == "nt"
    text = str(path)
    prefixed = text.startswith(LONG_PREFIX)
    if prefixed:
        rest = text[len(LONG_PREFIX):]
        if not os.path.isabs(rest) or os.path.splitdrive(rest)[0] == "":
            return ("input_long_path_relative",
                    "a prefixed path must name an absolute drive path")
        return None
    if is_windows and len(text) >= MAX_PATH:
        return ("input_long_path",
                f"{len(text)} characters is at or past MAX_PATH {MAX_PATH}; "
                f"the path must carry the {LONG_PREFIX} prefix")
    return None


def _read(source, is_windows):
    problem = check_path(source.path, is_windows=is_windows)
    if problem is not None:
        return Result(source.name, str(source.path), code=problem[0],
                      detail=problem[1])
    path = Path(source.path)
    try:
        exists = path.exists()
    except OSError as exc:
        return Result(source.name, str(source.path), found=False,
                      code="input_unreadable", detail=f"{type(exc).__name__}: {exc}")
    if not exists:
        if source.required:
            return Result(source.name, str(source.path), found=False,
                          code="input_missing", detail="the input does not exist")
        # An absent optional input is neither a failure nor a value: it is
        # counted apart, so it can never be read as an empty document.
        return Result(source.name, str(source.path), found=False, required=False,
                      code=None, detail="optional and absent")
    if path.is_dir():
        return Result(source.name, str(source.path), found=True,
                      required=source.required, code="input_not_a_file",
                      detail="the input is a directory")
    try:
        raw = path.read_bytes()
    except (OSError, ValueError) as exc:
        # A file that exists but cannot be read is never an empty document.
        return Result(source.name, str(source.path), found=True,
                      code="input_unreadable", detail=f"{type(exc).__name__}: {exc}")
    if not raw:
        return Result(source.name, str(source.path), found=True, read_bytes=0,
                      code="input_empty", detail="the file is zero bytes")
    payload = raw
    if source.kind != "bytes":
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            return Result(source.name, str(source.path), found=True,
                          read_bytes=len(raw), code="input_unreadable",
                          detail=f"not UTF-8 text: {exc}")
        if not text.strip():
            return Result(source.name, str(source.path), found=True,
                          read_bytes=len(raw), code="input_empty",
                          detail="the file holds whitespace only")
        try:
            payload = json.loads(text)
        except ValueError as exc:
            return Result(source.name, str(source.path), found=True,
                          read_bytes=len(raw), code="input_shape",
                          detail=f"not JSON: {exc}")
        if source.kind == "json-object" and not isinstance(payload, dict):
            return Result(source.name, str(source.path), found=True,
                          read_bytes=len(raw), code="input_shape",
                          detail=f"a JSON object is required, found {type(payload).__name__}")
        if source.kind == "json-array" and not isinstance(payload, list):
            return Result(source.name, str(source.path), found=True,
                          read_bytes=len(raw), code="input_shape",
                          detail=f"a JSON array is required, found {type(payload).__name__}")
        if source.kind == "json" and not isinstance(payload, (dict, list)):
            return Result(source.name, str(source.path), found=True,
                          read_bytes=len(raw), code="input_shape",
                          detail=f"a JSON object or array is required, found {type(payload).__name__}")
    return Result(source.name, str(source.path), found=True, read_bytes=len(raw),
                  payload=payload)


def read_one(source, is_windows=None):
    """Read one source; never raises, so a caller gets a countable row."""
    if source.kind not in KINDS:
        raise InputRefused("input_unknown_kind",
                           f"{source.name!r} asks for {source.kind!r}; known: {list(KINDS)}",
                           name=source.name)
    return _read(source, is_windows)


@dataclass(frozen=True)
class InputSet:
    """Every row of one gate's read, plus the counts the report must carry."""

    results: tuple
    optional: tuple = ()

    def counts(self):
        found = sum(1 for row in self.results if row.found)
        read = sum(1 for row in self.results if row.ok and row.found)
        failed = sum(1 for row in self.results if row.code is not None)
        skipped = sum(1 for row in self.results
                      if not row.found and not row.required and row.code is None)
        return {"found": found, "read": read, "failed": failed,
                "skipped": skipped}

    def failures(self):
        return [row for row in self.results if not row.ok]

    def ok(self):
        return not self.failures()

    def row(self, name):
        for row in self.results:
            if row.name == name:
                return row
        raise InputRefused("inputs_none", f"no input named {name!r}",
                           counts=self.counts(), name=name)

    def value(self, name):
        row = self.row(name)
        if not row.ok:
            raise InputRefused(row.code, row.detail, counts=self.counts(),
                               name=name)
        return row.payload

    def require(self):
        """Raise with the counts when anything failed; return self otherwise."""
        if not self.results:
            raise InputRefused("inputs_none", "no input was named",
                               counts={"found": 0, "read": 0, "failed": 0})
        failed = self.failures()
        if failed:
            raise InputRefused("inputs_incomplete",
                               "; ".join(f"{row.name}: {row.code}" for row in failed),
                               counts=self.counts(), name=failed[0].name)
        return self

    def as_dict(self):
        counts = self.counts()
        out = {"ok": self.ok(), "found": counts["found"], "read": counts["read"],
               "failed": counts["failed"], "skipped": counts["skipped"],
               "results": [{"name": row.name, "path": str(row.path),
                            "found": row.found, "read_bytes": row.read_bytes,
                            "code": row.code, "detail": row.detail}
                           for row in self.results]}
        if not out["ok"]:
            out["code"] = "inputs_incomplete"
        return out


def read_inputs(sources, is_windows=None):
    """Read every source into one countable set; never raises for a bad input."""
    seen = set()
    results = []
    for source in sources:
        if source.name in seen:
            results.append(Result(source.name, str(source.path),
                                  code="input_duplicate_name",
                                  detail="two inputs share this name"))
            continue
        seen.add(source.name)
        results.append(read_one(source, is_windows=is_windows))
    return InputSet(tuple(results))


def read_required(sources, is_windows=None):
    """Read and require: one readable file among unreadable ones fails."""
    return read_inputs(sources, is_windows=is_windows).require()


def read_json_file(path, kind="json-object", name=None, required=True,
                   is_windows=None):
    """One JSON input through this module, returned parsed."""
    source = Source(name or "input", str(path), required=required, kind=kind)
    return read_required([source], is_windows=is_windows).value(source.name)


def _parse_inputs(values, kinds):
    sources = []
    for value in values or ():
        name, _, path = value.partition("=")
        if not name or not path:
            raise SystemExit(f"--input wants name=path, got {value!r}")
        sources.append(Source(name, path, kind=(kinds or {}).get(name, "bytes")))
    return sources


def _parse_pairs(values):
    out = {}
    for value in values or ():
        name, _, kind = value.partition("=")
        out[name] = kind
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read a gate's inputs; fail with counts.")
    parser.add_argument("--input", action="append", default=[], metavar="NAME=PATH")
    parser.add_argument("--kind", action="append", default=[], metavar="NAME=KIND")
    parser.add_argument("--optional", action="append", default=[], metavar="NAME=PATH")
    parser.add_argument("--check-path", metavar="PATH",
                        help="apply the long-path rule to PATH and print the answer")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    if args.check_path:
        problem = check_path(args.check_path)
        report = {"ok": problem is None, "path": args.check_path}
        if problem is not None:
            report.update(code=problem[0], detail=problem[1])
        print(json.dumps(report, indent=2))
        return 0 if problem is None else 1

    kinds = _parse_pairs(args.kind)
    for name in kinds:
        if name not in [v.partition("=")[0] for v in args.input]:
            print(json.dumps({"ok": False, "code": "input_unknown_kind",
                              "detail": f"--kind {name} names no --input"},
                             indent=2))
            return 1
    try:
        sources = _parse_inputs(args.input, kinds)
        for value in args.optional:
            name, _, path = value.partition("=")
            sources.append(Source(name, path, required=False,
                                  kind=kinds.get(name, "bytes")))
    except SystemExit as exc:
        print(json.dumps({"ok": False, "code": "input_shape", "detail": str(exc)},
                         indent=2))
        return 1
    inputs = read_inputs(sources)
    report = inputs.as_dict()
    if not report["ok"]:
        # One failure names its own code; several are reported as the set's.
        failed = inputs.failures()
        report["code"] = failed[0].code if len(failed) == 1 else "inputs_incomplete"
        report["set_code"] = "inputs_incomplete"
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
