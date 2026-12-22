#!/usr/bin/env python3
"""placement — agent rules live only in the root AGENTS.md (CTL-8), and CI says so.

CTL-8 (5 #5; AG/SoT D9 row). Three legs, each a red check rather than a note:

  * **another agent-instruction file** anywhere in the tree is
    `agent_rule_file_outside`: a `CLAUDE.md`, `GEMINI.md`, `.cursorrules`,
    `.windsurfrules`, `copilot-instructions.md` and the like. The `AGENTS.md` /
    `CLAUDE.md` pair is read by `core/paths.py::agent_rule_files` — one scan, not
    a second; this module adds the other names a host reads as instructions;
  * **a rule id defined outside the root file** is
    `rule_defined_outside_agents_md`: a Markdown line that *defines* a rule
    (`[CTL-8] ...` or `RULE-x: ...` at the start of a line) in any file but the
    root `AGENTS.md`. Citing an id in prose is not a definition, so the scope and
    step documents stay readable;
  * **a rule the root file does not carry** is `rule_outside_agents_md` (its
    quote is not there) or `rule_id_outside_agents_md` (it names an id the root
    file does not name) — decided by `core/rule_register.py`, which owns the
    ranked register and its keyed defaults.

Everything is read from the tree it is given, so a temp tree is a faithful test
and this repository is the CI case.

Stdlib only, Python 3.10.

CLI:
  python core/placement.py --check [--root .]
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-8-claude-md",
    "ctl-8-agent-rule-file-name",
    "ctl-8-rule-defined-outside",
)

import argparse
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402
import paths  # noqa: E402  (the one agent-file scan, STO-1/CTL-8)
import rule_register  # noqa: E402

AGENTS = "AGENTS.md"
# Names other hosts read as standing instructions; the AGENTS/CLAUDE pair is
# paths.agent_rule_files' business and is not repeated here.
EXTRA_RULE_NAMES = ("GEMINI.MD", "CLAUDE.LOCAL.MD", ".CURSORRULES",
                    ".WINDSURFRULES", ".CLINERULES", "COPILOT-INSTRUCTIONS.MD",
                    ".CONTINUERULES", "AGENT.MD", "SYSTEMPROMPT.MD")
RULE_DEFINITION = re.compile(
    r"^\s*(?:\[(?P<bracket>[A-Z]{2,6}-\d{1,3})\]\s|RULE-(?P<slug>[A-Za-z0-9_.-]+)\s*:)")
SKIP_DIRS = (".git", "__pycache__", "node_modules", "venv", ".venv")


def _walk(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for name in sorted(filenames):
            yield os.path.join(dirpath, name)


def scan_agent_files(root):
    """Every agent-instruction file except the repository-root AGENTS.md."""
    root = os.path.abspath(root)
    offenders = []
    for found in paths.agent_rule_files(root):
        offenders.append({"file": os.path.relpath(str(found), root).replace(os.sep, "/"),
                          "code": "agent_rule_file_outside",
                          "detail": "the root AGENTS.md is the only agent rule file"})
    for path in _walk(root):
        name = os.path.basename(path).upper()
        if name in EXTRA_RULE_NAMES:
            offenders.append({"file": os.path.relpath(path, root).replace(os.sep, "/"),
                              "code": "agent_rule_file_outside",
                              "detail": f"{name} is an agent rule file outside the "
                                        f"root {AGENTS}"})
    return offenders


def scan_rule_definitions(root):
    """A rule defined by any file other than the root AGENTS.md."""
    root = os.path.abspath(root)
    allowed = os.path.normcase(os.path.join(root, AGENTS))
    offenders = []
    for path in _walk(root):
        if os.path.normcase(path) == allowed or not path.endswith(".md"):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError as exc:
            offenders.append({"file": os.path.relpath(path, root).replace(os.sep, "/"),
                              "code": "rule_defined_outside_agents_md",
                              "detail": f"cannot be read: {type(exc).__name__}"})
            continue
        for number, line in enumerate(lines, 1):
            match = RULE_DEFINITION.match(line)
            if match:
                offenders.append({
                    "file": os.path.relpath(path, root).replace(os.sep, "/"),
                    "line": number,
                    "rule": match.group("bracket") or match.group("slug"),
                    "code": "rule_defined_outside_agents_md",
                    "detail": "a rule is defined outside the root AGENTS.md"})
    return offenders


def check(root=None, register=None):
    root = os.path.abspath(root or os.path.join(_HERE, os.pardir))
    report = {"ok": False, "root": root,
              "agents": os.path.join(root, AGENTS), "offenders": []}
    try:
        gate_base.read_required([gate_base.Source("agents",
                                                 os.path.join(root, AGENTS))])
    except gate_base.InputRefused as exc:
        report.update(code=exc.code, detail=str(exc), counts=exc.counts)
        return report
    report["offenders"] = scan_agent_files(root) + scan_rule_definitions(root)
    rules = rule_register.check(root=root, path=register)
    report["rules"] = {key: rules[key] for key in
                       ("ok", "code", "detail", "rules", "keyed")
                       if key in rules}
    report["rule_problems"] = rules.get("problems", [])
    report["counts"] = {"offenders": len(report["offenders"]),
                        "rules": rules.get("rules", 0)}
    if report["offenders"]:
        report["code"] = report["offenders"][0]["code"]
        report["detail"] = (f"{len(report['offenders'])} agent-rule placement "
                            f"problem(s)")
    elif not rules["ok"]:
        report["code"] = rules["code"]
        report["detail"] = rules.get("detail", "")
    else:
        report["ok"] = True
        report["code"] = None
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check agent-rule placement.")
    parser.add_argument("--check", action="store_true", required=True)
    parser.add_argument("--root", default=None)
    parser.add_argument("--register", default=None)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    report = check(root=args.root, register=args.register)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
