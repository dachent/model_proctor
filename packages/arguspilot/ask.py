#!/usr/bin/env python3
"""ask — the owner-facing ask: template, filter, and the owner's own command.

One ask is one message to the owner. The template's first rule is P3-35's: a
**hard blocker is the first thing in the message and it is alone**. When one is
present the message asks nothing else — no question, no option, no command —
and says so, because a blocker buried under three questions is how a lane waits
20 h for an answer it already had.

The rest of the message is one section per open item:

| field | shown as |
|---|---|
| `blocker` | first, alone, with its `why` and its `source` |
| `questions` | one numbered block each; every option is one line |
| `command` | the owner's command, rendered by `owner_command` only |
| `deadline` | one line last |

A shape this module does not understand is one typed `AskRefused`, never a
traceback: an object where a text belongs, an empty list where one option is
required, a number for an id (the lesson-3 rule of sprint 2's review).

The filter (`filter_ask`) and the owner-command renderer are S9's other half;
they are in this module because they are one work package (AUT-5, AUT-7,
AUT-8). `render_ask` alone is the template and never decides that an ask is
allowed.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/ask.py render --ask <ask.json>
  python packages/arguspilot/ask.py filter --ask <ask.json> --context <ctx.json>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
for _path in (str(_CORE), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

INTERFACE = "Ask"
CONTROLS = ("ctl-s9-ask-blocker-alone", "ctl-s9-ask-answered")
#: The ask kinds the template knows. `blocker` is not a kind: any kind may
#: carry one, and when it does that is all the owner sees.
KINDS = ("question", "signature", "settings", "done")

# -- the template -----------------------------------------------------------

BLOCKER_HEAD = "BLOCKER"
ALONE = "Nothing else is asked in this message until this is cleared."
QUESTION_HEAD = "QUESTION"
OPTION = re.compile(r"^\s*(?:\d+\.|[-*])\s+\S")
TEXT_LIMIT = 4000


class AskRefused(RuntimeError):
    """One typed refusal; `code` is a member of `CODES`."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _text(value, call, what, required=True):
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise AskRefused(call, "ask_shape", "%s is not text" % (what,))
    text = value.strip()
    if required and not text:
        raise AskRefused(call, "ask_shape", "%s is empty" % (what,))
    if len(text) > TEXT_LIMIT:
        raise AskRefused(call, "ask_shape",
                         "%s is longer than %d characters" % (what, TEXT_LIMIT))
    for line in text.splitlines():
        if line != line.strip():
            raise AskRefused(call, "ask_shape",
                             "%s has a padded line, which hides a block"
                             % (what,))
    return text


def _object(value, call, what):
    if not isinstance(value, dict):
        raise AskRefused(call, "ask_shape", "%s is not an object" % (what,))
    return value


def _list(value, call, what):
    if not isinstance(value, list):
        raise AskRefused(call, "ask_shape", "%s is not a list" % (what,))
    return value


def _blocker(ask, call):
    """The blocker, or None. One only: a second is a template refusal."""
    if "blockers" in ask:
        raise AskRefused(call, "ask_shape",
                         "one blocker only; a list of blockers is not one")
    if "blocker" not in ask or ask.get("blocker") in (None, {}, ""):
        return None
    body = _object(ask["blocker"], call, "blocker")
    return {"text": _text(body.get("text"), call, "blocker.text"),
            "why": _text(body.get("why"), call, "blocker.why", required=False),
            "source": _text(body.get("source"), call, "blocker.source",
                            required=False)}


def _questions(ask, call):
    rows = _list(ask.get("questions", []), call, "questions")
    out = []
    seen = set()
    for position, row in enumerate(rows, 1):
        one = _object(row, call, "questions[%d]" % position)
        qid = _text(one.get("id"), call, "questions[%d].id" % position)
        if qid in seen:
            raise AskRefused(call, "ask_shape", "question %r twice" % (qid,))
        seen.add(qid)
        text = _text(one.get("text"), call, "questions[%d].text" % position)
        options = _list(one.get("options", []), call,
                        "questions[%d].options" % position)
        if not options:
            raise AskRefused(call, "ask_shape",
                             "question %r has no option" % (qid,))
        clean = []
        for option in options:
            value = _text(option, call, "questions[%d].options" % position)
            if OPTION.match(value):
                raise AskRefused(call, "ask_shape",
                                 "an option carries its own marker: %r" % (value,))
            clean.append(value)
        if len(set(clean)) != len(clean):
            raise AskRefused(call, "ask_shape",
                             "question %r repeats an option" % (qid,))
        out.append({"id": qid, "text": text, "options": clean})
        for extra in ("step", "setting", "ruling", "action"):
            if extra in row:
                out[-1][extra] = row[extra]
    return out


def _command(ask, call):
    if ask.get("command") in (None, "", {}):
        return None
    return _object(ask["command"], call, "command")


def render_ask(ask):
    """The message text. A blocker displaces every other section, by design."""
    ask = _object(ask, "render", "the ask")
    kind = ask.get("kind", "question")
    if kind not in KINDS:
        raise AskRefused("render", "ask_shape", "unknown kind %r" % (kind,))
    blocker = _blocker(ask, "render")
    deadline = _text(ask.get("deadline"), "render", "deadline", required=False)
    if blocker is not None:
        lines = ["%s: %s" % (BLOCKER_HEAD, blocker["text"])]
        if blocker["why"]:
            lines.append("why: %s" % blocker["why"])
        if blocker["source"]:
            lines.append("source: %s" % blocker["source"])
        lines.append(ALONE)
        if deadline:
            lines.append("deadline: %s" % deadline)
        return "\n".join(lines) + "\n"
    questions = _questions(ask, "render")
    command = _command(ask, "render")
    if not questions and command is None:
        raise AskRefused("render", "ask_shape",
                         "an ask with no question, no command and no blocker")
    lines = []
    for one in questions:
        if lines:
            lines.append("")
        lines.append("%s %s" % (QUESTION_HEAD, one["id"]))
        lines.append(one["text"])
        for number, option in enumerate(one["options"], 1):
            lines.append("%d. %s" % (number, option))
    if command is not None:
        if lines:
            lines.append("")
        lines.append(_text(command.get("rendered"), "render",
                           "command.rendered"))
    if deadline:
        lines.append("deadline: %s" % deadline)
    return "\n".join(lines) + "\n"


def load_json(path, call):
    """One JSON file, or one typed refusal naming the path and the fault."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise AskRefused(call, "ask_unreadable",
                         "%s: %s" % (path, type(exc).__name__)) from None
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise AskRefused(call, "ask_unreadable",
                         "%s: not JSON (%s)" % (path, exc)) from None


# -- the filter ------------------------------------------------------------

#: What the filter refuses, one code each (R-S2-3: the module that raises it).
FILTER_CODES = (
    "ask_owner_rule_option",
    "ask_agent_can_do",
    "ask_already_answered",
    "ask_signature_not_authority",
    "ask_measurement_not_discriminating",
    "ask_foreign_setting_missing",
)
COMMAND_CODES = ("command_shell_unknown", "command_cmd_syntax",
                 "command_unparsed", "command_unsourced")
#: A settings ask is the owner's, always. Named here so a config cannot widen it.
SECURITY_SETTINGS = ("branch_restrictions", "merge_checks", "permissions",
                     "tracker_conditions", "tracker_automations", "account",
                     "app", "key", "branch_protection", "required_checks")
NEGATION = ("never", "no", "not", "without", "cannot", "skip", "bypass",
            "ignore", "drop", "remove")
STRONG_NEGATION = ("never", "no", "not", "cannot")
STOP = set("""a an and are as at be by can could do does for from has have if in
is it its may might must of on or should so than that the their them then there
these they this to was were what when where which who will with would you your""".split())
DIGEST = re.compile(r"^[0-9a-f]{64}$")


def _normal_words(text):
    return [word for word in re.findall(r"[a-z0-9]+", text.lower())
            if word not in STOP]


def _question_digest(text):
    import hashlib

    return hashlib.sha256(_normal_text(text).encode("utf-8")).hexdigest()


def _normal_text(text):
    return " ".join(_normal_words(text))


def _contradicts(option, rule):
    """True when one says the rule and the other its negation."""
    option, rule = _normal_text(option), _normal_text(rule)
    if not option or not rule:
        return False
    if option == rule or option in rule or rule in option:
        return True
    left, right = set(option.split()), set(rule.split())
    overlap = len(left & right) / float(max(1, len(left | right)))
    if overlap < 0.45:
        return False
    option_negates = any(word in NEGATION for word in left)
    rule_negates = any(word in NEGATION for word in right)
    if option_negates != rule_negates:
        return True
    rule_strong = any(word in STRONG_NEGATION for word in right)
    option_strong = any(word in STRONG_NEGATION for word in left)
    return rule_strong and not option_strong


def _answered(question, context):
    """C4_2: an answered question is not asked again, by id or by its text."""
    record = context.get("answered") or []
    if not isinstance(record, list):
        raise AskRefused("filter", "ask_shape",
                         "context.answered is not a list")
    digest = _question_digest(question["text"])
    for one in record:
        if not isinstance(one, dict):
            raise AskRefused("filter", "ask_shape",
                             "an answered row is not an object")
        if one.get("question_id") == question["id"]:
            return one
        stored = one.get("digest")
        if isinstance(stored, str) and stored.lower() == digest:
            return one
    return None


def _rule_check(question, rules):
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("text"), str):
            raise AskRefused("filter", "ask_shape",
                             "a ruled owner rule is not {id, text}")
        text = rule["text"]
        if _normal_text(question["text"]) == _normal_text(text):
            raise AskRefused(
                "filter", "ask_owner_rule_option",
                "question %r is the owner's own ruled rule %r; a ruling is "
                "never re-offered" % (question["id"], rule.get("id")))
        for option in question["options"]:
            if _contradicts(option, text):
                raise AskRefused(
                    "filter", "ask_owner_rule_option",
                    "option %r in question %r equals or contradicts the owner's "
                    "ruled rule %r" % (option, question["id"], rule.get("id")))


def _capability_check(question, capabilities):
    step = question.get("step")
    if step is None:
        return
    if not isinstance(step, dict):
        raise AskRefused("filter", "ask_shape", "a step is an object")
    tool = step.get("tool")
    if not isinstance(tool, str) or not tool:
        return
    if step.get("owner_only") is True:
        return
    if tool in capabilities:
        raise AskRefused(
            "filter", "ask_agent_can_do",
            "question %r asks for %r, which this agent's own tools hold (%s); "
            "the agent does the step" % (question["id"], step.get("what", tool),
                                         tool))


def _signature_check(question, authority_steps):
    step = question.get("step") or {}
    if not isinstance(step, dict):
        raise AskRefused("filter", "ask_shape", "a step is an object")
    if step.get("kind") != "sign":
        return
    named = step.get("authority")
    if named not in authority_steps:
        raise AskRefused(
            "filter", "ask_signature_not_authority",
            "question %r asks for a signature on %r, which is not an "
            "authority step (%s)" % (question["id"], named,
                                     ", ".join(sorted(authority_steps))))


def _measurement_check(question):
    ruling = question.get("ruling")
    if ruling is None:
        return
    if not isinstance(ruling, dict):
        raise AskRefused("filter", "ask_shape", "a ruling is an object")
    measurement = ruling.get("measurement")
    if not isinstance(measurement, dict):
        raise AskRefused(
            "filter", "ask_measurement_not_discriminating",
            "ruling %r has no registered measurement; a definitional ruling is "
            "not an option" % (ruling.get("id"),))
    results = measurement.get("results")
    by_name = measurement.get("by_name") is True
    distinct = measurement.get("distinct")
    values = list(results.values()) if isinstance(results, dict) else []
    if by_name or distinct is False or (values and len(set(map(str, values))) < 2):
        raise AskRefused(
            "filter", "ask_measurement_not_discriminating",
            "ruling %r: its measurement answers by the candidate's name or "
            "gives one result for every candidate; it cannot be offered"
            % (ruling.get("id"),))


def _setting_check(question, context):
    """A security setting is the owner's ask; a foreign missing one is not."""
    setting = question.get("setting")
    if setting is None:
        return None
    if not isinstance(setting, dict):
        raise AskRefused("filter", "ask_shape", "a setting is an object")
    name = setting.get("name")
    if not isinstance(name, str) or not name:
        raise AskRefused("filter", "ask_shape", "a setting has no name")
    project = context.get("project")
    if setting.get("missing") is True:
        if project not in ("harness", "test"):
            reason = setting.get("reason") or "absent"
            raise AskRefused(
                "filter", "ask_foreign_setting_missing",
                "project %r: the mandatory setting %r is %s; its dispatch is "
                "refused and the owner is not asked to change it"
                % (project, name, reason))
    security = setting.get("security") is True or name in SECURITY_SETTINGS
    if not security:
        return None
    for field in ("old", "new", "why"):
        if not isinstance(setting.get(field), str) or not setting[field].strip():
            raise AskRefused("filter", "ask_shape",
                             "a security-setting ask names its %s" % (field,))
    return {"setting": name, "old": setting["old"], "new": setting["new"],
            "why": setting["why"], "routed": "owner"}


def _authority_question(question, context):
    """AUT-1: an action wrongly marked as the owner's is released, not asked."""
    action = question.get("action")
    if action is None:
        return None
    if not isinstance(action, dict) or not isinstance(action.get("action"), str):
        raise AskRefused("filter", "ask_shape",
                         "an action row is {action, marked, owners}")
    known = context.get("authority_actions") or []
    if not isinstance(known, list):
        raise AskRefused("filter", "ask_shape",
                         "context.authority_actions is not a list")
    for one in known:
        if not isinstance(one, dict):
            raise AskRefused("filter", "ask_shape",
                             "an authority row is not an object")
        if one.get("action") != action["action"]:
            continue
        if one.get("owners") is False:
            return {"released": action["action"],
                    "reason": one.get("reason") or "the register records it "
                    "as the lane's action"}
        if one.get("owners") is True:
            return {"asked": action["action"]}
    raise AskRefused("filter", "ask_shape",
                     "action %r is in no authority row; an unknown owner does "
                     "not become an ask" % (action["action"],))


def filter_ask(ask, context, *, done_module=None, command_runner=None):
    """Filter one ask, then render what survives. A refusal is raised, typed.

    Returns `{"ask", "rendered", "blocker", "released", "routed", "answered"}`.
    `released` names an action the register says is the lane's, with its reason;
    `routed` names a settings ask that is the owner's by rule.
    """
    ask = _object(ask, "filter", "the ask")
    context = _object(context, "filter", "the context")
    kind = ask.get("kind", "question")
    if kind not in KINDS:
        raise AskRefused("filter", "ask_shape", "unknown kind %r" % (kind,))
    rules = context.get("rules") or []
    capabilities = context.get("capabilities") or []
    authority_steps = set(context.get("authority_steps") or [])
    if not isinstance(rules, list) or not isinstance(capabilities, list):
        raise AskRefused("filter", "ask_shape",
                         "context.rules and context.capabilities are lists")
    questions = _questions(ask, "filter")
    blocker = _blocker(ask, "filter")
    kept, released, routed = [], [], []
    body = None
    if blocker is None:
        for one in questions:
            if _answered(one, context) is not None:
                raise AskRefused(
                    "filter", "ask_already_answered",
                    "question %r was answered already; a re-ask is not an ask"
                    % (one["id"],))
            _rule_check(one, rules)
            _capability_check(one, capabilities)
            _signature_check(one, authority_steps)
            _measurement_check(one)
            verdict = _authority_question(one, context)
            if verdict is not None and "released" in verdict:
                released.append(verdict)
                continue
            routing = _setting_check(one, context)
            if routing is not None:
                routed.append(routing)
                one = dict(one)
                one["text"] = ("%s (the setting %s changes from %r to %r; "
                               "why: %s)"
                               % (one["text"], routing["setting"],
                                  routing["old"], routing["new"],
                                  routing["why"]))
            kept.append(one)
        if ask.get("command") not in (None, "", {}):
            owner = ask.get("owner") or context.get("owner") or {}
            command = owner_command(dict(ask["command"], owner=owner),
                                    context.get("sources") or {},
                                    runner=command_runner)
            body = command["rendered"]
        if kind == "done":
            body = done_body(ask.get("done"), done_module)
    if not kept and blocker is None and body is None:
        return {"ask": ask, "rendered": "", "blocker": None,
                "released": released, "routed": routed,
                "answered": False, "nothing": True}
    message = {"kind": kind, "blocker": blocker, "questions": kept,
               "deadline": ask.get("deadline")}
    if body is not None:
        message["command"] = {"rendered": body}
    rendered = render_ask(message)
    return {"ask": ask, "rendered": rendered, "blocker": blocker,
            "released": released, "routed": routed, "answered": False,
            "nothing": False}


def done_body(done, done_module=None):
    """S6's Done body, called and never copied. The module arrives or not."""
    if not isinstance(done, dict):
        raise AskRefused("filter", "ask_shape",
                         "a Done ask carries its ticket, record, verdict, items")
    if done_module is None:
        try:
            import done_ask as done_module           # noqa: F811
        except ImportError:
            raise AskRefused(
                "filter", "done_unavailable",
                "packages/arguspilot/done_ask.py is not in this tree (S6-C); "
                "S9 never writes a second Done body") from None
    try:
        return done_module.ask_body(done["ticket"], done["record"],
                                    done["verdict"], done.get("items") or ())
    except KeyError as exc:
        raise AskRefused("filter", "ask_shape",
                         "the Done ask has no %s" % (exc,)) from None
    except AskRefused:
        raise
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "done_unavailable"
        raise AskRefused("filter", code, str(exc)) from None


# -- the owner's command (AUT-8) -------------------------------------------

PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
#: cmd.exe syntax that is not PowerShell syntax. `%VAR%` and `/b` switches are
#: the shapes the owner's PowerShell parse either rejects or would run wrongly.
CMD_SYNTAX = (re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%"),
              re.compile(r"(?i)^\s*@?echo\s+off\b"),
              re.compile(r"(?i)\bif\s+errorlevel\b"),
              re.compile(r"(?i)\bdel\s+/[qsf]\b"),
              re.compile(r"(?i)\bdir\s+/[bsw]\b"),
              re.compile(r"(?i)\bset\s+[A-Za-z_][A-Za-z0-9_]*="))
PARSE_SCRIPT = """$text = [Console]::In.ReadToEnd()
$tokens = $null
$errors = $null
[void][System.Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }
exit 0
"""


def detect_owner(environ=None, *, recorded_at=""):
    """The owner's shell, detected once and recorded with its evidence."""
    environ = dict(os.environ if environ is None else environ)
    if environ.get("PSModulePath") or environ.get("POWERSHELL_DISTRIBUTION_CHANNEL"):
        shell, why = "powershell", "PSModulePath is in the environment"
    elif environ.get("ComSpec") and os.name == "nt":
        shell, why = "cmd", "no PowerShell marker; ComSpec only"
    else:
        shell, why = "unknown", "no shell marker"
    return {"shell": shell, "why": why, "recorded_at": recorded_at,
            "source": "environment"}


def _powershell_parse(text):
    """Parse, do not run. `pwsh` missing is a refusal, never a pass."""
    with tempfile.TemporaryDirectory(prefix="ask-parse-") as scratch:
        script = Path(scratch) / "parse.ps1"
        script.write_text(PARSE_SCRIPT, encoding="utf-8", newline="\n")
        try:
            done = subprocess.run(
                ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(script)],
                input=text, capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            raise AskRefused("owner_command", "command_unparsed",
                             "pwsh is not on this host; the command cannot be "
                             "parse-checked and is not shown") from None
        except subprocess.TimeoutExpired:
            raise AskRefused("owner_command", "command_unparsed",
                             "the PowerShell parser did not answer in 30 s")
    if done.returncode != 0:
        detail = (done.stdout or done.stderr or "").strip().splitlines()
        raise AskRefused("owner_command", "command_unparsed",
                         detail[0] if detail else "the parser refused it")
    return True


def _resolve(sources, spec):
    if not isinstance(spec, dict):
        return None
    kind, key = spec.get("kind"), spec.get("key")
    if kind not in ("git_remote", "config", "ledger"):
        return None
    if not isinstance(key, str) or not key:
        return None
    part = sources.get(kind)
    if isinstance(part, dict):
        return part.get(key)
    return None


def owner_command(command, sources, *, runner=None):
    """Render the owner's command only when its shell, syntax and sources hold.

    Every identifier travels as a token with a named source; the template holds
    no value of its own. The command is parsed with the owner's shell parser
    before it is returned, and a cmd.exe-syntax command for a PowerShell owner
    is refused without being parsed at all.
    """
    command = _object(command, "owner_command", "the command")
    owner = command.get("owner") or {}
    if not isinstance(owner, dict):
        raise AskRefused("owner_command", "ask_shape", "owner is an object")
    shell = owner.get("shell")
    if shell not in ("powershell", "cmd"):
        raise AskRefused("owner_command", "command_shell_unknown",
                         "the owner's shell is %r; a command is not shown "
                         "unparsed" % (shell,))
    template = _text(command.get("template"), "owner_command",
                     "command.template")
    tokens = _object(command.get("tokens", {}), "owner_command",
                     "command.tokens")
    values = {}
    for name, one in tokens.items():
        token = _object(one, "owner_command", "token %r" % (name,))
        value = _text(token.get("value"), "owner_command", "token %r" % (name,))
        actual = _resolve(sources, token.get("source"))
        if actual is None:
            raise AskRefused(
                "owner_command", "command_unsourced",
                "token %r carries a typed value with no readable source (%r); "
                "an identifier is read from git remote, config or ledger"
                % (name, token.get("source")))
        if str(actual) != value:
            raise AskRefused(
                "owner_command", "command_unsourced",
                "token %r does not match its source %r: typed values are not "
                "shown" % (name, token.get("source")))
        values[name] = value
    text = template
    for name in PLACEHOLDER.findall(template):
        if name not in values:
            raise AskRefused("owner_command", "command_unsourced",
                             "template placeholder %r has no sourced token"
                             % (name,))
    for name, value in values.items():
        text = text.replace("{%s}" % name, value)
    if PLACEHOLDER.search(text):
        raise AskRefused("owner_command", "command_unsourced",
                         "an unresolved placeholder survives rendering")
    if shell == "powershell":
        for pattern in CMD_SYNTAX:
            if pattern.search(text):
                raise AskRefused(
                    "owner_command", "command_cmd_syntax",
                    "the owner's shell is PowerShell and the command carries "
                    "cmd.exe syntax (%s)" % (pattern.pattern,))
        parse = runner or _powershell_parse
        parse(text)
    else:
        for marker in ("$(", "|", ">&"):
            if marker in text:
                raise AskRefused("owner_command", "command_cmd_syntax",
                                 "the owner's shell is cmd and the command "
                                 "carries PowerShell syntax (%r)" % (marker,))
    command["rendered"] = text
    command["owner"] = owner
    return command


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ask")
    sub = parser.add_subparsers(dest="verb", required=True)
    render = sub.add_parser("render")
    render.add_argument("--ask", required=True)
    filt = sub.add_parser("filter")
    filt.add_argument("--ask", required=True)
    filt.add_argument("--context", required=True)
    args = parser.parse_args(argv)
    try:
        body = load_json(args.ask, args.verb)
        if args.verb == "render":
            answer = {"ok": True, "rendered": render_ask(body)}
        else:
            context = load_json(args.context, "filter")
            answer = dict(filter_ask(body, context), ok=True)
            answer.pop("ask", None)
    except AskRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1
    if args.verb == "render":
        print(answer["rendered"], end="")
    else:
        print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
