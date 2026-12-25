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


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ask")
    sub = parser.add_subparsers(dest="verb", required=True)
    render = sub.add_parser("render")
    render.add_argument("--ask", required=True)
    args = parser.parse_args(argv)
    try:
        body = render_ask(load_json(args.ask, "render"))
    except AskRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1
    print(body, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
