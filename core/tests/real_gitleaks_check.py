#!/usr/bin/env python3
"""AF-1, run by hand where the pinned tool is installed: the real gitleaks.

The real program answers `version` with its bare number and `--version` with
`gitleaks version 8.28.0`; the observer asks the second and still demands the
name. The two answers themselves are the unit suite's business
(`test_s4_preflight_binary.py`), which proves them on a fake that answers both
forms and goes on proving the refusal of a program that names another; those
nodes must run on every machine, so nothing here is discovered by the suite.

This file is the check that needs the program: it is not `test*.py`, it holds
no TestCase, and it does not skip. Where the pinned gitleaks is not installed,
or the file that is installed is not the pinned bytes, it FAILS, says which,
and exits 1.

Run: python core/tests/real_gitleaks_check.py -v
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import paths  # noqa: E402
import preflight  # noqa: E402

LOCK = ROOT / "versions.lock.json"


def pinned():
    body = json.loads(LOCK.read_text(encoding="utf-8"))
    return body["components"]["gitleaks"]


def candidate(tools):
    """The same candidates the observer reads, in the same order."""
    root = Path(tools)
    for one in (root / "gitleaks.exe", root / "gitleaks",
                root / "gitleaks.cmd", root / "gitleaks.bat",
                root.parent / "gitleaks" / "gitleaks.exe",
                root.parent / "gitleaks.exe"):
        if one.is_file():
            return one
    return None


def fail(message):
    sys.stderr.write("FAIL: %s\n" % message)
    return 1


def check_the_real_binary_answers_the_two_forms_as_the_lock_says(pin, binary):
    """(problem or "", the two answers): the real program's own two forms."""
    bare = subprocess.run([str(binary), "version"],
                          capture_output=True, text=True, timeout=120)
    dashed = subprocess.run([str(binary), "--version"],
                            capture_output=True, text=True, timeout=120)
    if bare.returncode != 0:
        return bare.stderr, {}
    if bare.stdout.strip() != pin["version"]:
        return ("the real binary's `version` is not the bare number: %r"
                % bare.stdout.strip()), {}
    if "gitleaks" in bare.stdout.lower():
        return ("the real binary's `version` names itself: %r"
                % bare.stdout.strip()), {}
    if dashed.returncode != 0:
        return dashed.stderr, {}
    if dashed.stdout.strip() != "gitleaks version " + pin["version"]:
        return ("the real binary's `--version` does not name itself: %r"
                % dashed.stdout.strip()), {}
    return "", {"bare": bare.stdout.strip(), "dashed": dashed.stdout.strip()}


def check_the_observer_reads_the_real_binary(pin, tools, binary):
    """(problem or ""): the observer answers the pinned version from this file."""
    seen = preflight.observe(
        "gitleaks", environ=dict(os.environ, BVH_PATH_TOOLS=str(tools)))
    if "error" in seen:
        return "the observer answered an error: %r" % (seen,)
    if seen["version"] != pin["version"]:
        return "the observer's version is not the pin: %r" % (seen,)
    if Path(seen["source"]) != binary:
        return "the observer read another file than %s: %r" % (binary, seen)
    return ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.parse_args(argv)
    pin = pinned()
    tools = paths.get("tools", os.environ)
    binary = candidate(tools)
    if binary is None:
        return fail("the pinned gitleaks %s is not installed under %s"
                    % (pin["version"], tools))
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    if digest != pin["sha256"]:
        return fail("%s is not the pinned gitleaks %s (sha256 %s...)"
                    % (binary, pin["version"], digest[:12]))
    problem, answers = check_the_real_binary_answers_the_two_forms_as_the_lock_says(
        pin, binary)
    if problem:
        return fail("%s: %s" % (binary, problem))
    problem = check_the_observer_reads_the_real_binary(pin, tools, binary)
    if problem:
        return fail(problem)
    print("ok: %s answers %s and %s" % (binary, answers["bare"], answers["dashed"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
