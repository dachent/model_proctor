#!/usr/bin/env python3
"""rule_register — one ranked rule register, checked against the root AGENTS.md.

CTL-7 and CTL-8 (5 #5; AG, SoT D9 row). Lesson #5: prose rules contradicted code
defaults and each other, ~41.6 h lost. Two things follow, and both are checked
here rather than reviewed:

  * **one register.** `docs/controls/rule-register.json` is a *derived index* of
    the ranked rules whose only home is the repository-root `AGENTS.md` (CTL-8:
    harness agent rules live only there). Each rule carries a `locator` — its
    heading and a quote — and the check resolves that locator in the root file:
    a rule whose quote is not there is `rule_outside_agents_md`, and a rule that
    names a requirement id (`cites`) the root file does not carry is
    `rule_id_outside_agents_md`. Tolerance is zero in the direction that matters:
    every register entry must be *in* the root file;
  * **a rule with a config key carries the key and its required value**, and a
    shipped default that contradicts it fails CI
    (`default_contradicts_rule`). The default is read from the shipped artifact
    itself — the workflow's `python-version`, the name of the required job, the
    command that holds the baseline floor, the install line — so a PR that
    changes one of them is red here, not in a review note.

Nothing in this module writes the root `AGENTS.md`; a register entry that is not
there is a red check, and the fix is a reviewed edit of the rule file. The
`--write` mode drafts the index from the citations the root file carries, for a
human to rank and to key; CI runs `--check` only.

Stdlib only, Python 3.10.

CLI:
  python core/rule_register.py --check [--root .] [--register docs/controls/rule-register.json]
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-7-keyed-default",
    "ctl-7-rule-outside-agents-md",
    "ctl-7-rule-id-outside-agents-md",
    "ctl-7-rank-duplicate",
)

import argparse
import importlib.util
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402

SCHEMA = "bvh.rules/1"
REGISTER_PATH = "docs/controls/rule-register.json"
AGENTS = "AGENTS.md"
FIELDS = ("id", "rank", "cites", "locator", "text", "config_key",
          "required_value", "default_source")
ID = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
CITATION = re.compile(r"\b[A-Z]{2,5}-\d{1,3}\b")
HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


class RuleRefused(RuntimeError):
    """The register cannot be read or is not a register."""

    def __init__(self, code, detail=None, problems=None):
        self.code = code
        self.detail = detail or ""
        self.problems = tuple(problems or ())
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


def agents_path(root):
    return os.path.join(os.path.abspath(root), AGENTS)


def register_path(root, path=None):
    if path is None:
        return os.path.join(os.path.abspath(root), *REGISTER_PATH.split("/"))
    return path if os.path.isabs(path) else os.path.join(os.path.abspath(root), path)


def citation_ids(text):
    """Every requirement id the root rule file names, e.g. CTL-8, STO-1."""
    return set(CITATION.findall(text or ""))


def sections(text):
    """[(heading, body)] split on Markdown headings; level-1 '#' included."""
    out = []
    heading = ""
    body = []
    for line in (text or "").splitlines():
        match = HEADING.match(line)
        if match:
            out.append((heading, "\n".join(body)))
            heading = match.group(2)
            body = []
        else:
            body.append(line)
    out.append((heading, "\n".join(body)))
    return out


def locate(text, locator):
    """(code, detail) when the rule is not under its heading in the root file."""
    if not isinstance(locator, dict):
        return ("rule_register_shape", "locator must be an object")
    heading = locator.get("heading")
    quote = locator.get("quote")
    if not isinstance(heading, str) or not isinstance(quote, str) or len(quote) < 8:
        return ("rule_register_shape",
                "a locator names a heading and a quote of at least 8 characters")
    matches = [body for name, body in sections(text)
               if name.strip().lower() == heading.strip().lower()]
    if not matches:
        return ("rule_outside_agents_md",
                f"heading {heading!r} is not in the root {AGENTS}")
    if len(matches) > 1:
        return ("rule_outside_agents_md",
                f"heading {heading!r} is not unique in the root {AGENTS}")
    if quote not in matches[0]:
        return ("rule_outside_agents_md",
                f"the rule's text is not under {heading!r} in the root {AGENTS}")
    return None


def _source_problem(rule, root):
    source = rule.get("default_source")
    if not isinstance(source, dict):
        return ("rule_register_shape", "a keyed rule names a default_source object")
    if "file" in source:
        path = source["file"]
        resolved = path if os.path.isabs(path) else os.path.join(os.path.abspath(root),
                                                                *path.split("/"))
        source_row = gate_base.Source("default", resolved)
        try:
            text = gate_base.read_required([source_row]).value("default").decode("utf-8")
        except UnicodeDecodeError:
            text = gate_base.read_required([source_row]).value("default").decode(
                "utf-8", "replace")
        pattern = source.get("pattern")
        if not isinstance(pattern, str):
            return ("rule_register_shape", "a file default_source names a pattern")
        match = re.search(pattern, text, re.M)
        if not match:
            return ("default_source_pattern_missing",
                    f"{pattern!r} is not in {path}")
        expect = source.get("expect")
        if expect == "present":
            return None
        actual = match.group(1) if match.groups() else match.group(0)
        if str(actual) != str(expect):
            return ("default_contradicts_rule",
                    f"{path} carries {actual!r}, the rule requires {expect!r}")
        return None
    if "module" in source:
        path = source["module"]
        resolved = path if os.path.isabs(path) else os.path.join(os.path.abspath(root),
                                                                *path.split("/"))
        if not os.path.isfile(resolved):
            return ("default_source_missing", f"{path} does not exist")
        spec = importlib.util.spec_from_file_location(
            "_rule_default_" + os.path.basename(resolved)[:-3], resolved)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except BaseException as exc:  # a default that cannot be read is not a default
            return ("default_source_unreadable",
                    f"{path}: {type(exc).__name__}: {exc}")
        attr = source.get("attr")
        if not isinstance(attr, str) or not hasattr(module, attr):
            return ("default_source_missing", f"{path} has no {attr!r}")
        actual = getattr(module, attr)
        if isinstance(actual, (tuple, list)):
            actual = list(actual)
        if actual != source.get("expect"):
            return ("default_contradicts_rule",
                    f"{path}:{attr} is {actual!r}, the rule requires "
                    f"{source.get('expect')!r}")
        return None
    return ("rule_register_shape",
            "a default_source names a file or a module")


def load(root, path=None):
    """The register's rules, shape-checked; refused, never read as empty."""
    resolved = register_path(root, path)
    document = gate_base.read_required(
        [gate_base.Source("register", resolved, kind="json-object")]).value("register")
    if document.get("schema") != SCHEMA:
        raise RuleRefused("rule_register_shape",
                          f"schema must be {SCHEMA!r}, found "
                          f"{document.get('schema')!r}")
    rules = document.get("rules")
    if not isinstance(rules, list) or not rules:
        raise RuleRefused("rule_register_shape", "rules must be a non-empty array")
    problems = []
    seen_ids = set()
    seen_ranks = set()
    for rule in rules:
        if not isinstance(rule, dict):
            problems.append({"id": None, "code": "rule_register_shape",
                             "detail": "a rule must be an object"})
            continue
        missing = [field for field in FIELDS if field not in rule]
        if missing:
            problems.append({"id": rule.get("id"),
                             "code": "rule_register_shape",
                             "detail": f"missing field(s) {missing}"})
            continue
        if not isinstance(rule["id"], str) or not ID.match(rule["id"]):
            problems.append({"id": rule.get("id"), "code": "rule_register_shape",
                             "detail": "id must be a stable lowercase slug"})
        elif rule["id"] in seen_ids:
            problems.append({"id": rule["id"], "code": "rule_id_duplicate",
                             "detail": "two rules share this id"})
        else:
            seen_ids.add(rule["id"])
        rank = rule["rank"]
        if not isinstance(rank, int) or isinstance(rank, bool):
            problems.append({"id": rule.get("id"), "code": "rule_register_shape",
                             "detail": "rank must be an integer"})
        elif rank in seen_ranks:
            problems.append({"id": rule.get("id"), "code": "rule_rank_duplicate",
                             "detail": f"rank {rank} is used twice"})
        else:
            seen_ranks.add(rank)
        if not isinstance(rule.get("text"), str) or len(rule["text"]) < 8:
            problems.append({"id": rule.get("id"), "code": "rule_register_shape",
                             "detail": "text must be the rule in one sentence"})
    if problems:
        raise RuleRefused("rule_register_shape",
                          f"{len(problems)} problem(s) in {resolved}",
                          problems=problems)
    return tuple(dict(rule) for rule in rules)


def check(root=None, path=None):
    """The CI answer: every rule located in the root file, every key matching."""
    root = os.path.abspath(root or os.path.join(_HERE, os.pardir))
    resolved = register_path(root, path)
    report = {"ok": False, "root": root, "register": resolved,
              "agents": agents_path(root), "problems": []}
    source = gate_base.Source("agents", agents_path(root))
    try:
        agents = gate_base.read_required([source]).value("agents").decode("utf-8")
        rules = load(root, path)
    except (RuleRefused, gate_base.InputRefused) as exc:
        report.update(code=getattr(exc, "code", "rule_register_shape"),
                      detail=getattr(exc, "detail", str(exc)))
        report["problems"] = list(getattr(exc, "problems", ()))
        return report
    cited = citation_ids(agents)
    report["citations"] = sorted(cited)
    for rule in rules:
        problem = locate(agents, rule["locator"])
        if problem is None and rule.get("cites"):
            if not isinstance(rule["cites"], str) or rule["cites"] not in cited:
                problem = ("rule_id_outside_agents_md",
                           f"{rule['cites']!r} is not named in the root {AGENTS}")
        if problem is None and rule.get("config_key"):
            try:
                problem = _source_problem(rule, root)
            except gate_base.InputRefused as exc:
                problem = (exc.code, str(exc))
        if problem is not None:
            report["problems"].append({"id": rule["id"], "code": problem[0],
                                       "detail": problem[1]})
    keyed = [rule for rule in rules if rule.get("config_key")]
    report.update(rules=len(rules), keyed=len(keyed),
                  ranks=sorted(rule["rank"] for rule in rules))
    if report["problems"]:
        report["code"] = report["problems"][0]["code"]
        report["detail"] = report["problems"][0]["detail"]
    else:
        report["ok"] = True
        report["code"] = None
    return report


def draft(root=None):
    """A starting index from the citations the root file already carries.

    The draft is a scaffold for a human to rank and key: every entry's quote is
    the sentence the citation sits in, and `--check` decides whether it is real.
    """
    root = os.path.abspath(root or os.path.join(_HERE, os.pardir))
    agents = gate_base.read_required(
        [gate_base.Source("agents", agents_path(root))]).value("agents").decode("utf-8")
    quotes = {}
    for heading, body in sections(agents):
        for line in body.splitlines():
            for citation in citation_ids(line):
                text = line.strip().lstrip("-").strip()
                quotes.setdefault(citation, (heading, text[:160]))
    rules = []
    for rank, citation in enumerate(sorted(quotes), 1):
        heading, quote = quotes[citation]
        rules.append({"id": citation.lower(), "rank": rank, "cites": citation,
                      "locator": {"heading": heading, "quote": quote},
                      "text": f"the rule the root file states under {citation}",
                      "config_key": None, "required_value": None,
                      "default_source": None})
    return {"schema": SCHEMA, "rules": rules}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the ranked rule register.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true")
    group.add_argument("--write", action="store_true")
    parser.add_argument("--root", default=None)
    parser.add_argument("--register", default=None)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    if args.write:
        document = draft(args.root)
        target = register_path(args.root or os.path.join(_HERE, os.pardir),
                               args.register)
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2)
            handle.write("\n")
        print(json.dumps({"ok": True, "written": target,
                          "rules": len(document["rules"])}, indent=2))
        return 0
    report = check(root=args.root, path=args.register)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
