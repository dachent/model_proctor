#!/usr/bin/env python3
"""A child for the run-lease tests: it reports what the lease looked like when it
started, then optionally waits for a stop file.

It is a fixture, never shipped: its only job is to be a real process that the
launcher starts, so the tests can ask "was the lease already held when this
process began?" from inside the process.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--lib", required=True, help="the repository's core/")
    parser.add_argument("--marker", required=True)
    parser.add_argument("--wait", default=None, help="wait for this file to appear")
    parser.add_argument("--exit", type=int, default=0)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("brief", nargs="?", default=None,
                        help="the brief path the launcher passed")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    home = os.environ.get("KIMI_CODE_HOME")
    skills = None
    if home:
        folder = Path(home) / "skills"
        skills = sorted(one.name for one in folder.iterdir())             if folder.is_dir() else []
    # RUN-4#1's open half: the launcher sets KIMI_CODE_HOME and nothing else of
    # the home, so the child's HOME is the caller's. Reported, never judged here
    caller_home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    decoy = (Path(caller_home) / ".kimi-code" / "skills" / "a-decoy-skill"
             / "SKILL.md") if caller_home else None
    report = {"pid": os.getpid(), "cwd": os.getcwd(), "held": [],
              "brief": args.brief, "error": None,
              # RUN-4: the launcher gives its child its own home, and this is
              # what the child itself sees inside it
              "kimi_code_home": home,
              "home_skills": skills,
              "home_entries": (sorted(one.name for one in Path(home).iterdir())
                               if home and Path(home).is_dir() else []),
              "env": {name: os.environ.get(name) for name in
                      ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                       "XDG_CONFIG_HOME")},
              "caller_decoy_seen": bool(decoy and decoy.is_file())}
    try:
        sys.path.insert(0, args.lib)
        import lease_store  # noqa: E402

        store = lease_store.LeaseStore(args.db)
        try:
            report["held"] = [{"id": one.lease_id, "kind": one.kind,
                               "scope": one.scope, "owner_id": one.owner_id}
                              for one in store.held()]
        finally:
            store.close()
    except Exception as exc:                      # the test reports, it never guesses
        report["error"] = f"{type(exc).__name__}: {exc}"
    Path(args.marker).write_text(json.dumps(report), encoding="utf-8")

    if args.wait:
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            if os.path.exists(args.wait):
                break
            time.sleep(0.05)
    return args.exit


if __name__ == "__main__":
    sys.exit(main())
