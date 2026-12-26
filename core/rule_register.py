#!/usr/bin/env python3
"""rule_register — one ranked rule register, checked against the root AGENTS.md and CI.

CTL-7 and CTL-8 (5 #5; AG, SoT D9). Two things are checked here, and both
positively:

  * **the register is the root file's index.** `docs/controls/rule-register.json`
    holds the ranked rules whose only home is the repository-root `AGENTS.md`
    (CTL-8). Each rule has a locator (heading + quote) and its `text` must be the
    root file's own wording: a register text that is not in the section is
    `rule_text_not_in_agents`, a rule that names an id the root file never names
    is `rule_id_outside_agents_md`, and the rule ids are a fixed set — a rule
    added or removed is `rule_set_mismatch`. The control ids are read from
    `docs/controls/registry/<module>.json` (one file per module) and reported,
    never kept in a shared list here, so two packages that each add a control do
    not conflict; a control that leaves the registry is `control_registry`'s
    `retired`/`unregistered` finding, printed by name;
  * **a keyed rule carries the value the shipped configuration must have**, and
    the value is read from the configuration's **structure**, not from a regex
    over its text: `core/rule_register.py`'s own strict reader for
    `.github/workflows/ci.yml` understands mappings, lists, block scalars and
    comments, and **refuses what it cannot read** (`ci_unreadable`) — the standard
    library has no YAML parser and none is added. A comment that mentions a value
    is a comment; a value that differs from `required_value` is
    `default_contradicts_rule`.

The CI checks the register names (S1, so the new gates cannot be switched off
quietly): the required job id is `suites` with **no `name:` override**, no `if`
and no `continue-on-error`; the suite list contains `core/tests`; and every
required command is a line of an unconditional step — the registry check, the
register check, the placement check, the seed runner and the baseline floor.

Stdlib only, Python 3.10.

CLI:
  python core/rule_register.py --check [--root .] [--register docs/controls/rule-register.json]
"""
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

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-7-keyed-default",
    "ctl-7-rule-outside-agents-md",
    "ctl-7-rule-id-outside-agents-md",
    "ctl-7-rank-duplicate",
    "ctl-7-ci-command-missing",
    "ctl-7-ci-command-conditional",
    "ctl-7-ci-suite-missing",
    "ctl-7-ci-job-renamed",
    "ctl-7-rule-set-mismatch",
    "ctl-7-rule-text-not-in-agents",
    "ctl-7-base-env-pinned",
)

SCHEMA = "bvh.rules/1"
REGISTER_PATH = "docs/controls/rule-register.json"
REGISTRY_DIR = "docs/controls/registry"
AGENTS = "AGENTS.md"
CI_PATH = ".github/workflows/ci.yml"
FIELDS = ("id", "rank", "cites", "locator", "text", "config_key",
          "required_value", "default_source")
RULE_IDS = ("agent-rules-single-file", "one-write-path", "python-version",
            "required-check-name", "baseline-floor", "windows-runner")
REQUIRED_JOB = "suites"
REQUIRED_SUITES = ("packages/arguspilot/tests",
                   "harnesses/kimi-code/delegate/tests",
                   "harnesses/kimi-code/runner/tests",
                   "harnesses/kimi-code/replay/tests",
                   "harnesses/kimi-code/wirewatch/tests",
                   "harnesses/kimi-code/loop/tests",
                   "core/tests",
                   "scripts/tests",
                   "evals/tests")
ID = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
CITATION = re.compile(r"\b[A-Z]{2,5}-\d{1,3}\b")
HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
KEY = re.compile(r"^[A-Za-z0-9_.-]+$")


class RuleRefused(RuntimeError):
    """The register or the configuration cannot be read or is not a register."""

    def __init__(self, code, detail=None, problems=None):
        self.code = code
        self.detail = detail or ""
        self.problems = tuple(problems or ())
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


# --------------------------------------------------------------------------
# A strict reader for the parts of ci.yml this check needs. Anything it cannot
# read is a refusal, never a guess; comments are comments.
# --------------------------------------------------------------------------
def _indent_of(line):
    return len(line) - len(line.lstrip(" "))


def _strip_comment(value):
    quote = None
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ('"', "'"):
            quote = char
            continue
        if char == "#" and index and value[index - 1] in " \t":
            return value[:index].rstrip()
    return value.rstrip()


def _reject(line, number):
    stripped = line.strip()
    if "\t" in line[:_indent_of(line) + 1]:
        raise RuleRefused("ci_unreadable", f"line {number}: tab indentation")
    for marker, why in (("&", "anchor"), ("*", "alias"), ("<<:", "merge key")):
        if stripped.startswith(marker) or stripped.startswith("- " + marker):
            raise RuleRefused("ci_unreadable", f"line {number}: {why}")


def _flow_list(text, number):
    """A flat flow sequence of scalars (`[main, "integration/**"]`) or a refusal."""
    body = text.strip()[1:-1].strip()
    if not body:
        return []
    out = []
    for item in body.split(","):
        item = item.strip()
        if not item:
            raise RuleRefused("ci_unreadable", f"line {number}: empty flow item")
        if item[0] in ("{", "["):
            raise RuleRefused("ci_unreadable",
                              f"line {number}: nested flow collection")
        if item[0] in ('"', "'"):
            if len(item) < 2 or item[-1] != item[0]:
                raise RuleRefused("ci_unreadable", f"line {number}: unterminated quote")
            item = item[1:-1]
        out.append(item)
    return out


def _scalar(value, number):
    text = _strip_comment(value).strip()
    if not text:
        return ""
    if text[0] == "[":
        if not text.endswith("]"):
            raise RuleRefused("ci_unreadable", f"line {number}: unterminated flow list")
        return _flow_list(text, number)
    if text[0] == "{":
        if text.replace(" ", "") == "{}":
            return {}
        raise RuleRefused("ci_unreadable", f"line {number}: flow mapping")
    if text[0] in ('"', "'"):
        if len(text) < 2 or text[-1] != text[0]:
            raise RuleRefused("ci_unreadable", f"line {number}: unterminated quote")
        return text[1:-1]
    return text


def parse_ci(text):
    """A strict mapping/list reader for ci.yml; refuses what it cannot read."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    rows = []
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.strip().startswith("#"):
            continue
        if not line.strip():
            continue
        _reject(line, number)
        rows.append((number, _indent_of(line), line.strip()))
    if not rows:
        raise RuleRefused("ci_unreadable", "the workflow is empty")

    def block(index, indent):
        number, _indent, stripped = rows[index]
        if stripped.startswith("- "):
            return sequence(index, indent)
        return mapping(index, indent)

    def mapping(index, indent):
        out = {}
        while index < len(rows):
            number, current, stripped = rows[index]
            if current < indent:
                break
            if current > indent:
                raise RuleRefused("ci_unreadable",
                                  f"line {number}: unexpected indentation")
            if stripped.startswith("- "):
                break
            key, sep, rest = stripped.partition(":")
            if not sep or not KEY.match(key):
                raise RuleRefused("ci_unreadable", f"line {number}: not a mapping entry")
            if key in out:
                raise RuleRefused("ci_unreadable", f"line {number}: duplicate key {key!r}")
            rest = rest.strip()
            if rest in ("|", "|-", ">", ">-"):
                index += 1
                chunk = []
                while index < len(rows) and rows[index][1] > indent:
                    chunk.append(rows[index][2] if not rows[index][2].startswith("#")
                                 else "")
                    index += 1
                out[key] = "\n".join(chunk)
                continue
            if rest.startswith("#"):
                rest = ""
            if rest == "":
                index += 1
                if index < len(rows) and rows[index][1] > indent:
                    out[key], index = block(index, rows[index][1])
                else:
                    out[key] = None
                continue
            out[key] = _scalar(rest, number)
            index += 1
        return out, index

    def sequence(index, indent):
        out = []
        while index < len(rows):
            number, current, stripped = rows[index]
            if current != indent or not stripped.startswith("- "):
                break
            content = stripped[2:].strip()
            if not content:
                index += 1
                if index < len(rows) and rows[index][1] > indent:
                    item, index = block(index, rows[index][1])
                else:
                    item = None
                out.append(item)
                continue
            key, sep, rest = content.partition(":")
            if sep and KEY.match(key):
                # An inline mapping start: "- name: x" with more keys below.
                item = {}
                inner_indent = indent + 2
                if rest.strip() in ("|", "|-", ">", ">-"):
                    index += 1
                    chunk = []
                    while index < len(rows) and rows[index][1] > indent:
                        chunk.append(rows[index][2])
                        index += 1
                    item[key] = "\n".join(chunk)
                elif rest.strip():
                    item[key] = _scalar(rest, number)
                    index += 1
                else:
                    index += 1
                    if index < len(rows) and rows[index][1] > indent:
                        item[key], index = block(index, rows[index][1])
                    else:
                        item[key] = None
                if index < len(rows) and rows[index][1] == inner_indent \
                        and not rows[index][2].startswith("- "):
                    more, index = mapping(index, inner_indent)
                    item.update(more)
                out.append(item)
                continue
            out.append(_scalar(content, number))
            index += 1
        return out, index

    document, index = block(0, rows[0][1])
    if index != len(rows):
        raise RuleRefused("ci_unreadable", f"stopped at line {rows[index][0]}")
    if not isinstance(document, dict):
        raise RuleRefused("ci_unreadable", "the workflow is not a mapping")
    return document


def _step_commands(step):
    run = step.get("run")
    if not isinstance(run, str):
        return []
    return [line.strip() for line in run.splitlines()]


def _conditional(unit):
    if not isinstance(unit, dict):
        return "not a mapping"
    if "if" in unit:
        return "an if"
    if str(unit.get("continue-on-error", "")).lower() == "true":
        return "continue-on-error"
    return None


REQUIRED_COMMANDS = (
    "python core/control_registry.py --check",
    "python core/rule_register.py --check",
    "python core/placement.py --check",
    "python core/seed_runner.py --all",
    "python core/interface_freeze.py --check --base $env:BVH_BASE_SHA",
    "python scripts/check_baseline.py --baseline docs/baseline/baseline.json "
    "--current current-counts.json",
)
REQUIRED_TRIGGERS = ("push", "pull_request")
# The two base values, pinned: anything else could name a base with no registry.
BASE_ENV = {"BVH_BASE_SHA": "${{ github.event.pull_request.base.sha }}",
            "BVH_BASE_SHA_PUSH": "${{ github.event.before }}"}
CHECK_LINE = "if ($LASTEXITCODE -ne 0) { exit 1 }"


def _step_lines(step):
    run = step.get("run")
    if not isinstance(run, str):
        return []
    return [line.strip() for line in run.splitlines()
            if line.strip() and not line.strip().startswith("#")]


def _conditional(unit, where):
    """Any form of `if` or `continue-on-error`, expressions included."""
    if not isinstance(unit, dict):
        return f"{where} is not a mapping"
    if "if" in unit:
        return f"{where} carries an if"
    if "continue-on-error" in unit:
        return f"{where} carries continue-on-error"
    return None


def evaluate_ci(document):
    """(values, problems) from the workflow's structure."""
    problems = []
    triggers = document.get("on")
    if isinstance(triggers, str):
        triggers = [triggers]
    if isinstance(triggers, dict):
        triggers = list(triggers)
    if not isinstance(triggers, list):
        triggers = []
    absent = [trigger for trigger in REQUIRED_TRIGGERS if trigger not in triggers]
    if absent:
        problems.append({"code": "ci_trigger_missing", "detail": absent})
    jobs = document.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise RuleRefused("ci_unreadable", "the workflow names no jobs")
    if REQUIRED_JOB not in jobs:
        raise RuleRefused("ci_job_missing",
                          f"the required job {REQUIRED_JOB!r} is not in jobs")
    job = jobs[REQUIRED_JOB]
    job_problem = _conditional(job, f"job {REQUIRED_JOB!r}")
    if job_problem:
        problems.append({"code": "ci_job_conditional", "detail": job_problem})
    if isinstance(job, dict) and "name" in job:
        problems.append({"code": "ci_job_renamed",
                         "detail": f"job {REQUIRED_JOB!r} sets name {job.get('name')!r}; "
                                   f"the required check is the job id"})
    steps = job.get("steps") if isinstance(job, dict) else None
    if not isinstance(steps, list) or not steps:
        raise RuleRefused("ci_unreadable",
                          f"job {REQUIRED_JOB!r} has no steps list")
    values = {"ci.required_job": REQUIRED_JOB,
              "ci.runs_on": job.get("runs-on"),
              "ci.python_version": None,
              "ci.suite_list": None,
              "ci.commands": None}
    for step in steps:
        if not isinstance(step, dict):
            raise RuleRefused("ci_unreadable", "a step is not a mapping")
        with_ = step.get("with")
        if isinstance(with_, dict) and "python-version" in with_:
            values["ci.python_version"] = with_["python-version"]
        lines = _step_lines(step)
        joined = chr(10).join(lines)
        # The suite list is the literal `$suites = @(` array of the suite step.
        if "$suites" in joined:
            found = re.findall(r'^\s*"([^"]+)",?\s*$', joined, re.M)
            if found:
                values["ci.suite_list"] = found
        for command in REQUIRED_COMMANDS:
            if command not in lines:
                continue
            problem = _conditional(step, f"the step of {command!r}")
            if problem:
                problems.append({"code": "ci_command_conditional",
                                 "detail": problem})
            # The command is the plain content of its own step: two lines, the
            # command and one failure check, and nothing else.
            if lines != [command, CHECK_LINE]:
                problems.append({"code": "ci_command_not_alone",
                                 "detail": f"{command!r} shares its step with "
                                           f"{[line for line in lines if line != command]}"})
            # Every required command that reads the base — the registry's own
            # check and anything that expands $env:BVH_BASE_SHA — needs the
            # pinned value on its own step, not a value it happens to inherit.
            # The registry's check needs **both**: on a push the previous head is
            # `BVH_BASE_SHA_PUSH`, and without it the comparison is HEAD with
            # itself, where a dropped pending row passes.
            if command == REQUIRED_COMMANDS[0] or "BVH_BASE_SHA" in command:
                env = step.get("env")
                if not isinstance(env, dict) or "BVH_BASE_SHA" not in env:
                    problems.append({"code": "ci_base_env_missing",
                                     "detail": f"{command!r} needs BVH_BASE_SHA on "
                                               f"its step"})
                else:
                    required = (BASE_ENV if command == REQUIRED_COMMANDS[0]
                                else {"BVH_BASE_SHA": BASE_ENV["BVH_BASE_SHA"]})
                    for key, value in required.items():
                        if key not in env:
                            problems.append({"code": "ci_base_env_missing",
                                             "detail": f"{command!r} needs "
                                                       f"{key} on its step"})
                            continue
                        if env[key] != value:
                            problems.append({
                                "code": "ci_base_env_value", "detail":
                                f"{key} must be exactly {value!r}, found "
                                f"{env[key]!r} on the step of {command!r}"})
            values.setdefault("_found", set()).add(command)
    found = values.pop("_found", set())
    missing = [command for command in REQUIRED_COMMANDS if command not in found]
    if missing:
        problems.append({"code": "ci_command_missing", "detail": missing})
    values["ci.commands"] = "present" if not missing else "missing"
    suites = values.get("ci.suite_list")
    if suites is None:
        problems.append({"code": "ci_suite_missing",
                         "detail": "the suite list is not in the job"})
    else:
        absent_suites = [suite for suite in REQUIRED_SUITES if suite not in suites]
        if absent_suites:
            problems.append({"code": "ci_suite_missing", "detail": absent_suites})
    return values, problems


# --------------------------------------------------------------------------
# The register
# --------------------------------------------------------------------------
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
    """[(heading, body)] split on Markdown headings."""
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


def _normal(text):
    """Whitespace collapsed, markdown emphasis and backticks dropped, lower case."""
    text = (text or "").replace("`", "").replace("*", "").replace("_", " ")
    return re.sub(r"\s+", " ", text).strip().lower()


def locate(text, locator):
    """(code, detail, section) when the rule is not under its heading."""
    if not isinstance(locator, dict):
        return ("rule_register_shape", "locator must be an object", None)
    heading = locator.get("heading")
    quote = locator.get("quote")
    if not isinstance(heading, str) or not isinstance(quote, str) or len(quote) < 8:
        return ("rule_register_shape",
                "a locator names a heading and a quote of at least 8 characters", None)
    matches = [body for name, body in sections(text)
               if name.strip().lower() == heading.strip().lower()]
    if not matches:
        return ("rule_outside_agents_md",
                f"heading {heading!r} is not in the root {AGENTS}", None)
    if len(matches) > 1:
        return ("rule_outside_agents_md",
                f"heading {heading!r} is not unique in the root {AGENTS}", None)
    body = matches[0]
    if _normal(quote) not in _normal(body):
        return ("rule_outside_agents_md",
                f"the rule's quote is not under {heading!r} in the root {AGENTS}",
                body)
    return (None, None, body)


def _default_problem(rule, root, ci_values):
    source = rule.get("default_source")
    if not isinstance(source, dict):
        return ("rule_register_shape", "a keyed rule names a default_source object")
    if "ci" in source:
        selector = source["ci"]
        if selector not in ci_values:
            return ("default_source_missing", f"{selector!r} is not read from {CI_PATH}")
        actual = ci_values[selector]
    elif "module" in source:
        path = source["module"]
        resolved = path if os.path.isabs(path) else os.path.join(
            os.path.abspath(root), *path.split("/"))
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
    else:
        return ("rule_register_shape", "a default_source names ci or a module")
    expect = rule.get("required_value")
    if isinstance(actual, (tuple, list)) and isinstance(expect, list):
        actual = list(actual)
        if isinstance(actual, list) and set(actual) == set(expect):
            return None
    if isinstance(actual, str) and isinstance(expect, list):
        return ("default_contradicts_rule",
                f"{rule['config_key']} is {actual!r}, the rule requires {expect!r}")
    if actual != expect:
        return ("default_contradicts_rule",
                f"{rule['config_key']} is {actual!r}, the rule requires {expect!r}")
    return None


def _validated(document, resolved):
    """One validation of a register document: the file and the text both use it."""
    if not isinstance(document, dict):
        raise RuleRefused("rule_register_shape",
                          f"{resolved} is not an object")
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
            problems.append({"id": rule.get("id"), "code": "rule_register_shape",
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
        if bool(rule.get("config_key")) != bool(rule.get("required_value") is not None):
            problems.append({"id": rule.get("id"), "code": "config_key_missing",
                             "detail": "config_key and required_value come together"})
    if problems:
        raise RuleRefused("rule_register_shape",
                          f"{len(problems)} problem(s) in {resolved}",
                          problems=problems)
    return document, tuple(dict(rule) for rule in rules)


def load(root, path=None):
    """A register read from a folder (the repository's own file)."""
    resolved = register_path(root, path)
    document = gate_base.read_required(
        [gate_base.Source("register", resolved, kind="json-object")]).value("register")
    return _validated(document, resolved)


def load_text(text, source="the register"):
    """The same validation over a register's own text (the governed project's)."""
    try:
        document = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise RuleRefused("rule_register_shape",
                          f"{source} is not JSON: {exc}") from None
    return _validated(document, source)


def check(root=None, path=None):
    """The CI answer: the register against the root file and the workflow."""
    root = os.path.abspath(root or os.path.join(_HERE, os.pardir))
    resolved = register_path(root, path)
    report = {"ok": False, "root": root, "register": resolved,
              "agents": agents_path(root), "problems": []}
    try:
        agents = gate_base.read_required(
            [gate_base.Source("agents", agents_path(root))]).value("agents").decode("utf-8")
        document, rules = load(root, path)
        ci_text = gate_base.read_required(
            [gate_base.Source("ci", os.path.join(root, *CI_PATH.split("/")))]
        ).value("ci").decode("utf-8")
        ci_values, ci_problems = evaluate_ci(parse_ci(ci_text))
    except (RuleRefused, gate_base.InputRefused) as exc:
        report.update(code=getattr(exc, "code", "rule_register_shape"),
                      detail=getattr(exc, "detail", str(exc)))
        report["problems"] = list(getattr(exc, "problems", ()))
        return report
    report["problems"].extend(ci_problems)
    cited = citation_ids(agents)
    report["citations"] = sorted(cited)
    report["ci"] = {key: ci_values.get(key) for key in
                    ("ci.required_job", "ci.runs_on", "ci.python_version",
                     "ci.commands")}
    if ci_values.get("ci.suite_list") is not None:
        report["ci"]["suite_list"] = ci_values["ci.suite_list"]

    # The control ids are read from the registry folder, never kept in a shared
    # list: two packages that each add a control then merge without a conflict.
    try:
        registered = {row["id"] for row in _registry_controls(root)}
    except RuleRefused as exc:
        # A registry file that is empty, malformed or holds an entry without an
        # id is refused by name, never a traceback.
        report.update(code=exc.code, detail=exc.detail)
        return report
    report["control_ids"] = sorted(registered)
    for rule in rules:
        code, detail, body = locate(agents, rule["locator"])
        if code is None and rule.get("cites"):
            if not isinstance(rule["cites"], str) or rule["cites"] not in cited:
                code = "rule_id_outside_agents_md"
                detail = f"{rule['cites']!r} is not named in the root {AGENTS}"
        if code is None and _normal(rule["text"]) not in _normal(body):
            code = "rule_text_not_in_agents"
            detail = (f"the rule's text is not the root file's wording under "
                      f"{rule['locator'].get('heading')!r}")
        if code is None and rule.get("config_key"):
            result = _default_problem(rule, root, ci_values)
            if result is not None:
                code, detail = result
        if code is not None:
            report["problems"].append({"id": rule["id"], "code": code,
                                       "detail": detail})
    rule_ids = document.get("rule_ids") or []
    if (not isinstance(rule_ids, list) or not rule_ids
            or not all(isinstance(ident, str) and CITATION.fullmatch(ident)
                       for ident in rule_ids)):
        report["problems"].append({"code": "rule_register_shape",
                                   "detail": "rule_ids must list the rule ids "
                                             "placement may flag"})
        rule_ids = []
    for ident in rule_ids:
        if ident not in cited:
            report["problems"].append({"code": "rule_id_outside_agents_md",
                                       "detail": f"rule id {ident!r} is not named "
                                                 f"in the root {AGENTS}"})
    ids = {rule["id"] for rule in rules}
    missing = [rule for rule in RULE_IDS if rule not in ids]
    extra = sorted(ids - set(RULE_IDS))
    if (missing or extra) and not report["problems"]:
        report["problems"].append({"code": "rule_set_mismatch",
                                   "detail": {"missing": missing, "extra": extra}})
    records = document.get("records") or []
    if not isinstance(records, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("path"), str)
            or not row.get("reason") for row in records):
        report["problems"].append({"code": "rule_register_shape",
                                   "detail": "records must be path/reason objects"})
        records = []
    report["records"] = [row["path"] for row in records]
    report["rule_ids"] = sorted(rule_ids)
    keyed = [rule for rule in rules if rule.get("config_key")]
    report.update(rules=len(rules), keyed=len(keyed),
                  ranks=sorted(rule["rank"] for rule in rules))
    if report["problems"]:
        report["code"] = report["problems"][0]["code"]
        report["detail"] = str(report["problems"][0].get("detail", ""))
    else:
        report["ok"] = True
        report["code"] = None
    return report


def _registry_controls(root):
    """Every registered control, from the one file per module.

    A file that is empty, unreadable, not an object or not of this schema is
    refused by name with `control_registry_shape`; so is an entry that is not an
    object or names no id. Nothing is skipped quietly.
    """
    directory = os.path.join(os.path.abspath(root), *REGISTRY_DIR.split("/"))
    if not os.path.isdir(directory):
        return []
    rows = []
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        try:
            document = gate_base.read_required(
                [gate_base.Source("registry", path, kind="json-object")]
            ).value("registry")
        except gate_base.InputRefused as exc:
            raise RuleRefused("control_registry_shape",
                              f"{REGISTRY_DIR}/{name}: {exc.code}")
        if document.get("schema") != "bvh.controls.registry/1":
            raise RuleRefused("control_registry_shape",
                              f"{REGISTRY_DIR}/{name}: schema must be "
                              f"bvh.controls.registry/1")
        controls = document.get("controls")
        if not isinstance(controls, list) or not controls:
            raise RuleRefused("control_registry_shape",
                              f"{REGISTRY_DIR}/{name}: controls must be a non-empty "
                              f"array")
        for row in controls:
            if not isinstance(row, dict):
                raise RuleRefused("control_registry_shape",
                                  f"{REGISTRY_DIR}/{name}: an entry must be an object")
            if not isinstance(row.get("id"), str) or not row["id"]:
                raise RuleRefused("control_registry_shape",
                                  f"{REGISTRY_DIR}/{name}: an entry names no id "
                                  f"({row!r})")
            rows.append(row)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the ranked rule register.")
    parser.add_argument("--check", action="store_true", required=True)
    parser.add_argument("--root", default=None)
    parser.add_argument("--register", default=None)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    report = check(root=args.root, path=args.register)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
