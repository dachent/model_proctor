#!/usr/bin/env python3
"""conformance — run the frozen contract suite against one named adapter.

`core/contract_suite.py` is the check and `core/interfaces.py` is the contract;
this module is the **shipped entry point** that points the first at one adapter,
by file and attribute, and answers in one JSON document. TRK-2: one shared
conformance suite run against every adapter, so an adapter is not "in use" until
this call passes on it.

    python core/conformance.py --interface TrackerAdapter \
        --adapter core/tests/fakes/fake_tracker.py:FakeTracker

Three refusals, and no fourth:

  * `argument_missing` — the adapter spec or the interface name is not usable
    (no `path:Attr`, an empty half, a name that is not one of the frozen
    interfaces);
  * `adapter_unknown` — the file cannot be imported or does not name a
    callable; the detail names the exception type and never its traceback;
  * `adapter_refused` — the suite ran and the adapter failed it; the detail is
    the first line of the failing assertion, which is the suite's own words
    about the contract point, not the adapter's output.

A **skip** is a failure here: the suite runs in `implemented` mode, and an
adapter that cannot answer a call is not compliant (the counts below are what was
really run, never what was claimed).

`--interface` must be one of the interfaces `core/interfaces.py` declares; the
suite's cases, success calls and scenarios for it are the whole check, and the
run is `implemented` mode with **zero skips** — an adapter that cannot answer a
success call fails here rather than passing quietly.

Exit 0 and `"ok": true` with the counts when the adapter conforms, 1 and
`"ok": false` with the code when it does not.

Stdlib only, Python 3.10.

CLI:
  python core/conformance.py --interface <Name> --adapter <path>:<Attr>
"""
import argparse
import importlib.util
import json
import os
import sys

# 54: a command run inside a project writes nothing into it — set before the
# first harness module is imported, or the import itself leaves __pycache__.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-conformance-adapter-passes",)

DETAIL_LIMIT = 400


class _Case(unittest.TestCase):
    """A bare case: `check_interface` needs a test case to assert into."""

    interface = None
    factory = None

    def runTest(self):
        contract_suite.check_interface(self, self.interface,
                                       expect="implemented",
                                       factory=self.factory)


def _one_line(exc):
    """The first line of a failure, bounded: never a traceback."""
    text = str(exc).strip().splitlines()
    first = text[0] if text else type(exc).__name__
    return first[:DETAIL_LIMIT]


def _points(result):
    """Every contract point that failed, in the suite's own words.

    A run that stopped at its first failure would hide the rest behind it, so
    the whole suite runs and each failing point is named (bounded).
    """
    points = []
    for _test, text in result.failures + result.errors:
        lines = [line for line in text.strip().splitlines() if line.strip()]
        if lines:
            points.append(lines[-1][:DETAIL_LIMIT])
    return points


def load_adapter(spec):
    """The class `path:Attr` names, imported from that file, or a refusal.

    The spec is split on its **last** colon, and the attribute must be an
    identifier: a Windows path carries a colon of its own (`C:\\work\\a.py`), so a
    first-colon split would read the drive letter as the file.
    """
    path, sep, attr = str(spec or "").rpartition(":")
    if not sep or not path.strip() or not attr.strip().isidentifier():
        raise ifc.InterfaceRefused(
            "Conformance", "load_adapter", ifc.ARGUMENT_MISSING,
            "an adapter is <path>:<Attr>; the spec names no file or no attribute")
    target = os.path.abspath(path)
    if not os.path.isfile(target):
        raise ifc.InterfaceRefused(
            "Conformance", "load_adapter", ifc.ADAPTER_UNKNOWN,
            f"no such adapter file: {os.path.basename(target)}")
    directory = os.path.dirname(target)
    if directory not in sys.path:
        sys.path.insert(0, directory)
    name = "_conformance_" + os.path.splitext(os.path.basename(target))[0]
    try:
        spec_from = importlib.util.spec_from_file_location(name, target)
        module = importlib.util.module_from_spec(spec_from)
        spec_from.loader.exec_module(module)
    except SystemExit as exc:  # a file that exits on import is not an adapter
        raise ifc.InterfaceRefused(
            "Conformance", "load_adapter", ifc.ADAPTER_UNKNOWN,
            f"{os.path.basename(target)} exits while it is imported "
            f"(SystemExit: {_one_line(exc)})") from None
    except Exception as exc:  # a file that will not import is not an adapter
        raise ifc.InterfaceRefused(
            "Conformance", "load_adapter", ifc.ADAPTER_UNKNOWN,
            f"{os.path.basename(target)} cannot be imported "
            f"({type(exc).__name__}: {_one_line(exc)})") from None
    found = getattr(module, attr.strip(), None)
    if found is None:
        raise ifc.InterfaceRefused(
            "Conformance", "load_adapter", ifc.ADAPTER_UNKNOWN,
            f"{os.path.basename(target)} names no {attr.strip()!r}")
    if not callable(found):
        raise ifc.InterfaceRefused(
            "Conformance", "load_adapter", ifc.ADAPTER_UNKNOWN,
            f"{attr.strip()} is a {type(found).__name__}, not a constructible "
            "adapter")
    return found


def conform(interface, factory):
    """Run the frozen suite on `interface` for `factory`; refuse when it fails.

    Returns the counts, so a caller can report what was actually run rather than
    that "conformance passed".
    """
    if interface not in ifc.INTERFACE_METHODS:
        raise ifc.InterfaceRefused(
            "Conformance", "conform", ifc.ARGUMENT_MISSING,
            f"{interface!r} is not one of the frozen interfaces "
            f"({sorted(ifc.INTERFACE_METHODS)})")
    case = _Case()
    case.interface = interface
    case.factory = factory
    case.maxDiff = None
    result = unittest.TestResult()
    try:
        case.run(result)
    except Exception as exc:  # the harness around the suite, not the adapter
        raise ifc.InterfaceRefused(
            "Conformance", interface, ifc.ADAPTER_REFUSED,
            f"the suite could not run: {type(exc).__name__}: {_one_line(exc)}"
        ) from None
    skipped = [reason for _test, reason in result.skipped]
    if skipped:
        raise ifc.InterfaceRefused(
            "Conformance", interface, ifc.ADAPTER_REFUSED,
            f"the suite skipped {len(skipped)} call(s) and a skip is a "
            f"failure: {_one_line(skipped[0])}")
    points = _points(result)
    if points:
        detail = points[0]
        if len(points) > 1:
            detail += f" (and {len(points) - 1} more)"
        raise ifc.InterfaceRefused("Conformance", interface,
                                   ifc.ADAPTER_REFUSED, detail)
    return {"interface": interface,
            "methods": len(ifc.INTERFACE_METHODS[interface]),
            "cases": len([one for one in contract_suite.CASES
                          if one.interface == interface]),
            "calls": len([one for one in contract_suite.CALLS
                          if one.interface == interface]),
            "scenarios": len([one for one in contract_suite.SCENARIOS
                              if one.interface == interface])}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="run the frozen contract suite against one adapter")
    parser.add_argument("--interface",
                        help="one of: " + ", ".join(sorted(ifc.INTERFACE_METHODS)))
    parser.add_argument("--adapter",
                        help="<path to a .py file>:<the class to construct>")
    args = parser.parse_args(argv)
    try:
        if not args.interface or not args.adapter:
            raise ifc.InterfaceRefused(
                "Conformance", "main", ifc.ARGUMENT_MISSING,
                "--interface <Name> and --adapter <path>:<Attr> are both "
                "required")
        factory = load_adapter(args.adapter)
        summary = conform(args.interface, factory)
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail,
                          "interface": args.interface,
                          "adapter": os.path.basename(str(args.adapter))},
                         indent=2))
        return 1
    print(json.dumps(dict(summary, ok=True,
                          adapter=os.path.basename(args.adapter)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
