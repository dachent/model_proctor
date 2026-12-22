#!/usr/bin/env python3
"""placement — agent rules live only in the root AGENTS.md (CTL-8), and CI says so.

CTL-8 (5 #5; AG/SoT D9 row). Read positively: the root `AGENTS.md` is the **only**
agent-instruction file, and a rule is **defined** only where the register says it
is. Two legs, each a red check:

  * **instruction files.** Every file a host would read as standing instructions is
    an offender outside the root `AGENTS.md`: by name (`AGENTS.md`,
    `AGENTS.override.md`, `CLAUDE.md`, `CLAUDE.local.md`, `GEMINI.md`, `QWEN.md`,
    `KIMI.md`, `CONVENTIONS.md`, `copilot-instructions.md`, `.cursorrules`,
    `.windsurfrules`, `.clinerules`, `.rules`, `CLAUDE.txt`) and by directory
    (`.cursor/rules`, `.windsurf/rules`, `.claude/rules`, `.github/instructions`,
    `.clinerules`). Directories named `venv` or `node_modules` are not skipped:
    a rule file one level down is still a rule file. Junctions and symlinks are
    never followed (a reparse point is reported, not traversed). `SKILL.md` is
    not a standing-rules file and is not scanned;
  * **rule definitions.** A rule id on a line in one of the usual definition forms
    — a list item, bold, a heading, a table row, `ID:` or `RULE-x:` — in a file
    other than the root `AGENTS.md` is a definition when its text is **not** the
    root file's own wording. Where the format alone cannot decide (a bracket id at
    the start of a wrapped line, a blockquote, a fenced sample, a bare id) the
    text is compared with the root file: a restatement of a rule it carries, a
    continuation of the previous line and a code sample stay green, so prose that
    merely cites an id is not an offender.

The rule register (`core/rule_register.py`) owns the ranked rules and their keyed
values; this module owns where they may live.

Stdlib only, Python 3.10.

CLI:
  python core/placement.py --check [--root .]
"""
import argparse
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402
import rule_register  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-8-claude-md",
    "ctl-8-agent-rule-file-name",
    "ctl-8-rule-defined-outside",
    "ctl-8-instruction-folder",
    "ctl-8-rule-in-a-list",
    "ctl-8-rule-in-a-table",
)

AGENTS = "AGENTS.md"
INSTRUCTION_NAMES = ("AGENTS.MD", "AGENTS.OVERRIDE.MD", "CLAUDE.MD",
                     "CLAUDE.LOCAL.MD", "GEMINI.MD", "QWEN.MD", "KIMI.MD",
                     "CONVENTIONS.MD", "COPILOT-INSTRUCTIONS.MD",
                     ".CURSORRULES", ".WINDSURFRULES", ".CLINERULES", ".RULES",
                     "CLAUDE.TXT")
INSTRUCTION_DIRS = (".cursor/rules", ".windsurf/rules", ".claude/rules",
                    ".github/instructions", ".clinerules")
TEXT_SUFFIXES = (".md", ".mdc", ".txt", ".rst", ".adoc")
SKIP_DIRS = (".git",)
BULLET = re.compile(r"^(?P<marker>\s*(?:[-*+]\s+|\d{1,2}[.)]\s+|>\s*)?)")
ID = re.compile(r"[A-Z]{2,5}-\d{1,3}")
# The shapes an id can lead with, after the block marker is removed.
LEADING_BRACKET = re.compile(r"^\[(?P<a>[A-Z]{2,5}-\d{1,3})\]\s*:?\s*")
LEADING_BOLD_COLON = re.compile(r"^\*\*(?P<a>[A-Z]{2,5}-\d{1,3}):\*\*\s*")
LEADING_BOLD = re.compile(r"^\*\*(?P<a>[A-Z]{2,5}-\d{1,3})\*\*\s*:?\s*")
TRAILING_ID = re.compile(r"\((?P<a>[A-Z]{2,5}-\d{1,3})\)")
LEADING_PLAIN = re.compile(r"^(?P<a>[A-Z]{2,5}-\d{1,3})\s*(?::|[-–]|\s)\s*")
# A line that states a rule rather than citing one.
MODAL = re.compile(
    r"\b(must|may|shall|should|never|always|only|cannot|can not|forbidden|"
    r"required|refuses?|refused|allowed|do not|don't|no one|nobody)\b", re.I)
# A fixture repository is a sample, not the harness's rules.
FIXTURE_ROOTS = ("evals/fixtures",)
HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_reparse(path):
    try:
        stat = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return bool(getattr(stat, "st_file_attributes", 0)
                & FILE_ATTRIBUTE_REPARSE_POINT) or os.path.islink(path)


def _walk(root):
    """(file, in_instruction_dir) for every file, never traversing a reparse point."""
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        in_dir = any(rel_dir == name or rel_dir.startswith(name + "/")
                     for name in INSTRUCTION_DIRS)
        reparse = []
        keep = []
        for name in sorted(dirnames):
            if name in SKIP_DIRS:
                continue
            if _is_reparse(os.path.join(dirpath, name)):
                reparse.append(name)
                continue
            keep.append(name)
        dirnames[:] = keep
        for name in reparse:
            yield os.path.join(dirpath, name), False, True
        for name in sorted(filenames):
            yield os.path.join(dirpath, name), in_dir, False


def scan_agent_files(root):
    """Every agent-instruction file except the repository-root AGENTS.md.

    A sample repository kept as a fixture (`evals/fixtures/...`) is data, not a
    home for the harness's rules, and is not scanned as one.
    """
    root = os.path.abspath(root)
    allowed = os.path.normcase(os.path.join(root, AGENTS))
    offenders = []
    for path, in_dir, is_dir in _walk(root):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        if is_dir:
            offenders.append({"file": rel, "code": "agent_rule_file_unreadable",
                              "detail": "a reparse point is not followed; if it "
                                        "holds an agent rule file it is outside "
                                        "this scan"})
            continue
        name = os.path.basename(path).upper()
        in_fixture = any(rel == prefix or rel.startswith(prefix + "/")
                         for prefix in FIXTURE_ROOTS)
        if in_fixture:
            continue
        if name in INSTRUCTION_NAMES or in_dir:
            if os.path.normcase(path) == allowed:
                continue
            offenders.append({"file": rel, "code": "agent_rule_file_outside",
                              "detail": f"{name} is an agent rule file outside the "
                                        f"root {AGENTS}"})
    return offenders


def _text_files(root):
    root = os.path.abspath(root)
    for path, in_dir, is_dir in _walk(root):
        if is_dir:
            continue
        name = os.path.basename(path)
        if os.path.splitext(name)[1].lower() in TEXT_SUFFIXES:
            yield path


def _normal(text):
    return re.sub(r"\s+", " ", (text or "").replace("`", "").replace("*", " ")
                  ).strip().lower()


def _residual(line, match):
    rest = line[match.end():]
    rest = rest.strip()
    if rest.startswith("|"):
        rest = rest[1:]
    return rest.strip(" \t|:-")


def _block_item(line):
    """The line's block element and its text after the marker, or (None, line)."""
    stripped = line.strip()
    if not stripped:
        return None, ""
    match = HEADING.match(line)
    if match:
        return "heading", match.group(2)
    if stripped.startswith("|"):
        return "table", stripped
    match = BULLET.match(line)
    if match and match.group("marker"):
        marker = match.group("marker")
        kind = "quote" if marker.strip().startswith(">") else "item"
        return kind, line[match.end():]
    return "paragraph", stripped


def _table_id(text):
    cells = [cell.strip() for cell in text.strip().strip("|").split("|")]
    if cells and ID.fullmatch(cells[0]):
        return cells[0], " ".join(cells[1:])
    return None, ""


def _leading_id(text):
    """(id, residual) when the text leads with an id in a definition form."""
    text = text.strip()
    for pattern in (LEADING_BRACKET, LEADING_BOLD_COLON, LEADING_BOLD,
                    LEADING_PLAIN):
        match = pattern.match(text)
        if match:
            return match.group("a"), text[match.end():].strip()
    return None, ""


def _trailing_id(text):
    """`... (CTL-8).` — the root file's own form puts the id inside the line."""
    match = TRAILING_ID.search(text)
    if not match:
        return None, ""
    residual = (text[:match.start()] + " " + text[match.end():]).strip()
    return match.group("a"), residual


def scan_definitions(root, agents_text, records=(), known=()):
    """A rule defined by any file other than the root AGENTS.md.

    The decision is per line and by block element (list item, table row, heading,
    paragraph, quote), never by the line before it. A line counts only when its id
    is one the register knows (`rule_ids`), its text is not the root file's own
    wording, and the text states a rule (a modal or an imperative) rather than
    citing one; every other id-led line is a citation and is counted.

    `records` are the reviewed record directories: their citations are reported,
    not refused.
    """
    root = os.path.abspath(root)
    allowed = os.path.normcase(os.path.join(root, AGENTS))
    known_ids = {ident.upper() for ident in known}
    known_text = _normal(agents_text)
    offenders = []
    citations = 0
    for path in _text_files(root):
        if os.path.normcase(path) == allowed:
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError as exc:
            offenders.append({"file": os.path.relpath(path, root).replace(os.sep, "/"),
                              "code": "rule_defined_outside_agents_md",
                              "detail": f"cannot be read: {type(exc).__name__}"})
            continue
        fence = False
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        file_in_fixture = any(rel.startswith(prefix + "/") or rel == prefix
                              for prefix in FIXTURE_ROOTS)
        for number, line in enumerate(lines, 1):
            if line.strip().startswith("```"):
                fence = not fence
                continue
            if fence:
                continue
            kind, text = _block_item(line)
            if kind is None:
                continue
            rule_id, residual = (None, "")
            if kind == "table":
                rule_id, residual = _table_id(text)
            if rule_id is None:
                rule_id, residual = _leading_id(text)
            if rule_id is None and kind in ("paragraph", "item", "heading", "quote"):
                rule_id, residual = _trailing_id(text)
            if rule_id is None or rule_id not in known_ids:
                continue
            normal = _normal(residual)
            if not normal or normal in known_text or len(normal.split()) < 2:
                citations += 1
                continue
            if not MODAL.search(residual):
                citations += 1
                continue
            record = any(rel == prefix.rstrip("/")
                         or rel.startswith(prefix.rstrip("/") + "/")
                         for prefix in records)
            if file_in_fixture:
                citations += 1
                continue
            offenders.append({
                "file": rel, "line": number, "rule": rule_id,
                "code": ("record_citation" if record
                         else "rule_defined_outside_agents_md"),
                "detail": f"{rule_id} is defined outside the root {AGENTS}: "
                          f"{residual[:80]!r}"})
    return offenders, citations


def check(root=None, register=None):
    root = os.path.abspath(root or os.path.join(_HERE, os.pardir))
    report = {"ok": False, "root": root,
              "agents": os.path.join(root, AGENTS), "offenders": []}
    try:
        agents = gate_base.read_required(
            [gate_base.Source("agents", os.path.join(root, AGENTS))]
        ).value("agents").decode("utf-8-sig")
    except gate_base.InputRefused as exc:
        report.update(code=exc.code, detail=str(exc), counts=exc.counts)
        return report
    # The register's own completeness (rules, keyed values, CI) is
    # `core/rule_register.py --check`'s job, which CI runs as its own step. Here
    # the register is read for its shape and its record directories only.
    try:
        document, rule_rows = rule_register.load(root, register)
    except (rule_register.RuleRefused, gate_base.InputRefused) as exc:
        report.update(code=getattr(exc, "code", "rule_register_shape"),
                      detail=getattr(exc, "detail", str(exc)))
        return report
    raw_records = document.get("records") or []
    records = [row.get("path", "") if isinstance(row, dict) else str(row)
               for row in raw_records]
    rules = {"ok": True, "code": None, "rules": len(rule_rows),
             "record_dirs": records}
    known = document.get("rule_ids") or []
    findings, citations = scan_definitions(root, agents, records, known=known)
    findings = scan_agent_files(root) + findings
    report["record_citations"] = len([row for row in findings
                                      if row["code"] == "record_citation"])
    report["other_citations"] = citations
    report["rule_ids"] = sorted(known)
    report["offenders"] = [row for row in findings
                           if row["code"] != "record_citation"]
    report["rules"] = rules
    report["counts"] = {"offenders": len(report["offenders"]),
                        "rules": rules.get("rules", 0)}
    if report["offenders"]:
        report["code"] = report["offenders"][0]["code"]
        report["detail"] = (f"{len(report['offenders'])} agent-rule placement "
                            f"problem(s)")
        report["offender_names"] = sorted(
            {row["file"] for row in report["offenders"]})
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
