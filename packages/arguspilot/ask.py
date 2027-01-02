#!/usr/bin/env python3
"""ask — the owner-facing ask: template, filter, and the owner's own command.

An ask is one message, and every fact in it comes from a store at the moment of
rendering: the rule and ruling registers, the grant register's holds, the
definitional measurements, the ledger's asks and answers, the git remote, the
config and the ledger's intents. A fact the ask states about itself (`owners`,
`owner_only`, `distinct`, `by_name`, `missing`) is **not believed**: the store
decides, and a disagreement is refused by name.

| fact | read from |
|---|---|
| the owner's rules | `core/rule_register.load` + the register's `rulings` table |
| whether an action is the owner's | `grant_register.AuthorityRegister.holds`; the finding is recorded by `resolve_held_action` |
| a definitional ruling's candidates | `core/definitional.Definitional.measure` |
| answered questions and earlier asks | ledger events `answer` and `ask` |
| a command's identifiers | `git remote get-url origin`, the config, the ledger's intents |
| the owner's shell | the config's `owner_shell` (a recorded owner session); the environment proves nothing |

One rule holds the template: a **hard blocker is first and alone** (P3-35).
When one is present, no question, option or command is shown with it.

Every question states its kind — `decision`, `authority`, `setting`, `sign-in`
or `step` (with a tool). A question without one is refused. One bad question is
named in the message and the good ones still go (scene 5); an unreadable store
is no ask and one named refusal.

The only public way to a message is `filter_ask`; a caller cannot hand in a
pre-rendered command. Owner commands are parsed with the owner's shell parser
(`Parser::ParseInput` on stdin, never `-Command`), and every identifier-shaped
argument must be a token whose value was read from its named source.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/ask.py filter --state <state-root> --ask <ask.json>
      [--config <config.json>] [--repo <repo-root>]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import definitional  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import rule_register  # noqa: E402
import state_service  # noqa: E402

INTERFACE = "Ask"
CONTROLS = ("ctl-s9-ask-blocker-alone",)
KINDS = ("decision", "authority", "setting", "sign-in", "step")
ASK_KINDS = ("question", "signature", "settings", "done")
BLOCKER_HEAD = "BLOCKER"
ALONE = "Nothing else is asked in this message until this is cleared."
QUESTION_HEAD = "QUESTION"
REFUSED_HEAD = "REFUSED"
TEXT_LIMIT = 4000
DIGEST = re.compile(r"^[0-9a-f]{64}$")
PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
URLISH = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://|@[^\s]+:")
PATHISH = re.compile(r"[\\/]")
TICKETISH = re.compile(r"^[A-Z][A-Z0-9]{1,9}-[0-9]{1,6}$")
BRANCHISH = re.compile(r"^(refs/)?[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SLUGISH = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
YESNO = {"yes", "no", "ok", "okay", "true", "false"}


class AskRefused(RuntimeError):
    """One typed refusal; `code` names the rule that refused."""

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


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _normal_words(text):
    return [word for word in re.findall(r"[a-z0-9]+", text.lower())]


def _normal_text(text):
    return " ".join(_normal_words(text))


def _question_digest(text):
    return hashlib.sha256(_normal_text(text).encode("utf-8")).hexdigest()


STOP = set("""a an and are as at be by can could do does for from has have if in
is it its may might must of on or should so than that the their them then there
these they this to was were what when where which who will with would you your""".split())
NEGATION = ("never", "no", "not", "without", "cannot", "skip", "bypass",
            "ignore", "drop", "remove")
STRONG_NEGATION = ("never", "no", "not", "cannot")
SECURITY_SETTINGS = ("branch_restrictions", "merge_checks", "permissions",
                     "tracker_conditions", "tracker_automations", "account",
                     "app", "key", "branch_protection", "required_checks")


# -- the template (P3-35) ---------------------------------------------------

def _blocker(ask, call):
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
    out, seen = [], set()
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
            if re.match(r"^\s*(?:\d+\.|[-*])\s+\S", value):
                raise AskRefused(call, "ask_shape",
                                 "an option carries its own marker: %r" % (value,))
            clean.append(value)
        if len(set(clean)) != len(clean):
            raise AskRefused(call, "ask_shape",
                             "question %r repeats an option" % (qid,))
        kept = {"id": qid, "text": text, "options": clean}
        for extra in ("kind", "subject", "step", "setting", "action",
                      "ruling", "owners", "owner_only", "distinct", "by_name",
                      "missing", "reason", "authority_source", "tool"):
            if extra in one:
                kept[extra] = one[extra]
        out.append(kept)
    return out


def _render(question_rows, blocker, body, deadline, refused):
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
    lines = []
    for one in question_rows:
        if lines:
            lines.append("")
        lines.append("%s %s (%s)" % (QUESTION_HEAD, one["id"],
                                     one.get("kind")))
        lines.append(one["text"])
        for number, option in enumerate(one["options"], 1):
            lines.append("%d. %s" % (number, option))
    if body is not None:
        if lines:
            lines.append("")
        lines.append(body)
    if deadline:
        lines.append("deadline: %s" % deadline)
    if not lines:
        raise AskRefused("render", "ask_shape",
                         "an ask with no question, no command and no blocker")
    return "\n".join(lines) + "\n"


# -- the stores (W1) --------------------------------------------------------

def _event_rows(conn, entity):
    out = []
    for row in conn.execute(
            "SELECT id, payload FROM events WHERE entity_type=? ORDER BY seq",
            (entity,)):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            body = {"unreadable": "the event payload"}
        out.append((row["id"], body))
    return out


def _event_payloads(conn, entity):
    return [body for _event_id, body in _event_rows(conn, entity)]


def _config_sources(config):
    out = {}
    if not isinstance(config, dict):
        return out
    for key, value in config.items():
        if isinstance(value, (str, int, float, bool)):
            out[key] = value
        elif isinstance(value, dict):
            for inner, item in value.items():
                if isinstance(item, (str, int, float, bool)):
                    out["%s.%s" % (key, inner)] = item
    return out


def _git_remote(repo):
    try:
        done = subprocess.run(["git", "-C", str(repo), "remote", "get-url",
                               "origin"], capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if done.returncode != 0 or not done.stdout.strip():
        return {}
    return {"origin": done.stdout.strip()}


def _owner_shell(config):
    if not isinstance(config, dict):
        return None
    direct = config.get("owner_shell")
    if isinstance(direct, str) and direct:
        return direct
    owner = config.get("owner")
    if isinstance(owner, dict) and isinstance(owner.get("shell"), str):
        return owner["shell"]
    return None


def _store_in_force(state_root, config_path=None):
    """The one answer to "which store is in force"; a broken record refuses.

    After a schema change the store is a file beside the default one and the
    record names it (LED-1 R24); a reader that names `control.db` itself reads
    the old store -- AJ-2.
    """
    try:
        return state_service.store_path(state_root, config=config_path)
    except ifc.InterfaceRefused as exc:
        raise AskRefused("context", exc.code,
                         "the store in force cannot be read: %s: %s"
                         % (exc.code, exc.detail)) from None


def stores_context(state_root, config_path=None, repo=None, at=None, db_path=None):
    """Read the ask's facts from the stores; an unreadable store is no ask."""
    root = Path(state_root)
    db = Path(db_path) if db_path else _store_in_force(root, config_path)
    if not db.is_file():
        raise AskRefused("context", "store_unreadable",
                         "%s: the store is not there; no ask is rendered"
                         % (db,))
    try:
        ledger = ledger_module.Ledger.open(db)
        conn = ledger.connection()
        register = grant_register.AuthorityRegister(ledger)
        holds = register.holds()
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "store_unreadable"
        raise AskRefused("context", code,
                         "the store cannot be read: %s: %s"
                         % (type(exc).__name__, exc)) from None
    config = {}
    if config_path is not None:
        try:
            config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AskRefused("context", "config_unreadable",
                             "%s: %s" % (config_path, type(exc).__name__))
        if not isinstance(config, dict):
            raise AskRefused("context", "config_unreadable",
                             "the config is not an object")
    rules = []
    # the rule register is the harness's own; `repo` is the project's checkout
    # (the git remote's source), so it is read there only when it holds one
    roots = [Path(repo)] if repo else []
    roots.append(Path(config.get("rule_root") or _REPO))
    loaded, last = None, None
    for root in roots:
        try:
            loaded = rule_register.load(root)
            break
        except Exception as exc:                   # noqa: BLE001
            last = exc
    if loaded is None:
        code = getattr(last, "code", None) or "rules_unreadable"
        raise AskRefused("context", code,
                         "the rule register cannot be read: %s" % (last,)) from None
    rules = [{"id": one["id"], "text": one["text"]}
             for one in (loaded[1] if isinstance(loaded, tuple) else loaded)]
    try:
        rulings = [{"id": row["id"], "text": row["text"]}
                   for row in conn.execute(
                       "SELECT id, text FROM rulings "
                       "ORDER BY created_at, id")]
    except Exception as exc:                        # noqa: BLE001
        raise AskRefused("context", "store_unreadable",
                         "the register's rulings cannot be read: %s" % (exc,))
    ledger_ids = {}
    try:
        for row in conn.execute("SELECT key FROM remote_write_intents"):
            ledger_ids[row["key"]] = row["key"]
    except Exception:                               # noqa: BLE001
        ledger_ids = {}
    return {
        "state_root": str(root), "db": str(db), "ledger": ledger,
        "connection": conn, "register": register, "holds": holds,
        "rules": rules + rulings, "rulings": rulings,
        "answered": _event_payloads(conn, "answer"),
        "asks": _event_payloads(conn, "ask"),
        "ask_events": _event_rows(conn, "ask"),
        "config": config, "capabilities": list(config.get("agent_tools") or []),
        "owner_only": list(config.get("owner_only_steps") or []),
        "owner_shell": _owner_shell(config),
        "sources": {"git_remote": _git_remote(repo or _REPO),
                    "config": _config_sources(config),
                    "ledger": ledger_ids},
        "owner": {"shell": _owner_shell(config),
                  "recorded_at": (config.get("owner") or {}).get("recorded_at")
                  if isinstance(config.get("owner"), dict) else None},
        "at": at,
    }


def stores_for(ledger, register=None, config=None, repo=None, at=None):
    """The stores a shipped caller already holds (the governor, the Done gate)."""
    conn = ledger.connection()
    rules = []
    try:
        loaded = rule_register.load(Path(repo) if repo else _REPO)
        rules = [{"id": one["id"], "text": one["text"]}
                 for one in (loaded[1] if isinstance(loaded, tuple) else loaded)]
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "rules_unreadable"
        raise AskRefused("context", code,
                         "the rule register cannot be read: %s" % (exc,)) from None
    config = config if isinstance(config, dict) else {}
    return {"ledger": ledger, "connection": conn,
            "register": register, "holds": register.holds() if register else [],
            "rules": rules, "rulings": [], "answered": _event_payloads(conn, "answer"),
            "asks": _event_payloads(conn, "ask"),
        "ask_events": _event_rows(conn, "ask"), "config": config,
            "capabilities": list(config.get("agent_tools") or []),
            "owner_only": list(config.get("owner_only_steps") or []),
            "owner_shell": _owner_shell(config),
            "sources": {"git_remote": {}, "config": _config_sources(config),
                         "ledger": {}}, "owner": {"shell": _owner_shell(config)},
            "at": at}


def record_ask(stores, question_rows, *, ask_id=None):
    """Record the ask in the ledger, once per subject and text."""
    conn, ledger = stores["connection"], stores["ledger"]
    out = []
    for one in question_rows:
        subject = one.get("subject") or one["id"]
        payload = {"question_id": one["id"], "subject": subject,
                   "text_hash": _question_digest(one["text"]),
                   "kind": one.get("kind"), "state": "asked"}
        event_id = "ask:%s:%s" % (ask_id or one["id"], payload["text_hash"][:12])
        try:
            ledger.append(conn, ifc.Event(
                event_id=event_id, kind="note", entity_type="ask",
                entity_id=str(subject), at=stores.get("at") or _stamp(),
                payload=payload),
                ledger.current_revision(conn, "ask", str(subject)))
        except Exception as exc:                    # noqa: BLE001
            code = getattr(exc, "code", None) or "store_unreadable"
            if code in ("duplicate_event", "event_duplicate", "duplicate"):
                out.append({"event_id": event_id, "repeat": True})
                continue
            raise AskRefused("record", code, str(exc)) from None
        out.append(event_id)
        stores.setdefault("asks", []).append(payload)
    return out


def record_answer(stores, *, question_id=None, subject=None, text=None,
                  ask_id=None):
    """An owner answer, as the ledger holds it (C4_2's second key)."""
    conn, ledger = stores["connection"], stores["ledger"]
    subject = str(subject or question_id or ask_id or "")
    payload = {"question_id": question_id, "subject": subject,
               "ask_id": ask_id,
               "text_hash": _question_digest(text) if text else None}
    event_id = "answer:%s:%s" % (subject or "one", (payload["text_hash"] or "")[:12])
    try:
        ledger.append(conn, ifc.Event(
            event_id=event_id, kind="note", entity_type="answer",
            entity_id=subject, at=stores.get("at") or _stamp(), payload=payload),
            ledger.current_revision(conn, "answer", subject))
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "store_unreadable"
        if code not in ("duplicate_event", "event_duplicate", "duplicate"):
            raise AskRefused("record", code, str(exc)) from None
    stores.setdefault("answered", []).append(payload)
    return event_id


# -- the filter (W2, W4) ----------------------------------------------------

def _contradicts(option, rule):
    """Words, not letters; `No` never collides with `notes`."""
    left = [word for word in _normal_words(option) if word not in STOP]
    right = [word for word in _normal_words(rule) if word not in STOP]
    if not left or not right:
        return False
    if " ".join(left) == " ".join(right):
        return True
    # whole words, and a phrase: one common word such as "merge" inside a rule
    # says nothing about the rule
    short, long = sorted((left, right), key=len)
    if len(short) >= 3 and any(long[at:at + len(short)] == short
                               for at in range(len(long) - len(short) + 1)):
        return True
    overlap = len(set(left) & set(right)) / float(max(1, len(set(left) | set(right))))
    if overlap < 0.45:
        return False
    rule_strong = any(word in STRONG_NEGATION for word in right)
    option_strong = any(word in STRONG_NEGATION for word in left)
    if rule_strong != option_strong:
        return True
    return rule_strong and not option_strong


def _answered(question, stores):
    """An answer answers one ask: same subject AND same text or same ask event."""
    subject = str(question.get("subject") or question.get("setting")
                  or question.get("action") or "")
    digest = _question_digest(question["text"])
    for one in stores["answered"]:
        if not isinstance(one, dict):
            continue
        if not subject or one.get("subject") != subject:
            continue
        if one.get("text_hash") == digest:
            return one
        ask_id = one.get("ask_id")
        if ask_id:
            for event_id, body in stores.get("ask_events") or ():
                if event_id == ask_id and body.get("question_id") == question["id"] \
                        and body.get("subject") == subject:
                    return one
    return None


def _rule_check(question, rules):
    for rule in rules:
        text = rule["text"]
        if _normal_text(question["text"]) == _normal_text(text):
            return "ask_owner_rule_option", (
                "question %r is the owner's own ruled rule %r"
                % (question["id"], rule.get("id")))
        for option in question["options"]:
            if option.lower() in YESNO:
                continue
            if _contradicts(option, text):
                return "ask_owner_rule_option", (
                    "option %r equals or contradicts rule %r"
                    % (option, rule.get("id")))
        for option in question["options"]:
            if option.lower() in YESNO and _contradicts(question["text"], text):
                return "ask_owner_rule_option", (
                    "question %r asks what the rule %r already decides"
                    % (question["id"], rule.get("id")))
    return None


def _step_check(question, stores):
    step = question.get("step")
    if not isinstance(step, dict):
        return "ask_step_missing", "question %r is a step with no step row" % (
            question["id"],)
    tool = step.get("tool")
    if not isinstance(tool, str) or not tool:
        return "ask_step_missing", "step %r names no tool" % (question["id"],)
    configured = stores["owner_only"]
    owner_only = step.get("what") in configured or tool in configured
    if tool == "sign" and not owner_only:
        return "ask_signature_not_authority", (
            "question %r asks for a signature on %r, which is not an authority "
            "step" % (question["id"], step.get("what", tool)))
    claimed = question.get("owner_only")
    if claimed is not None and claimed is not owner_only:
        return "ask_fact_disagrees", (
            "question %r says owner_only=%r; the config says %r"
            % (question["id"], claimed, owner_only))
    if not owner_only and tool in stores["capabilities"]:
        return "ask_agent_can_do", (
            "question %r asks for %r, which the agent's own tools hold"
            % (question["id"], step.get("what", tool)))
    return None


#: AUT-1 R11: the owner's mandate set is fixed; a hold is not what makes an
#: action the owner's. An action in neither this table nor the lane's is UNKNOWN.
MANDATE_ACTIONS = (
    "merge into main", "merge to main", "merge main", "tag", "done",
    "ticket done", "sprint admission", "admit sprint", "waiver",
    "plan change", "change the plan", "security setting", "council",
    "council on code acceptance", "code acceptance",
)
LANE_ACTIONS = (
    "code", "verify", "review", "test", "run tests", "commit",
    "push branch", "merge ticket pr", "merge the ticket pull request",
    "open pull request",
)


def _action_table(action):
    """`owner`, `lane`, or None (unknown) — words, never substrings."""
    words = " ".join(_normal_words(action))
    if not words:
        return None
    tokens = words.split()
    for phrase in MANDATE_ACTIONS:
        if all(part in tokens for part in phrase.split()):
            return "owner"
    for phrase in LANE_ACTIONS:
        if words == phrase:
            return "lane"
    return None


def _authority_check(question, stores):
    action = question.get("action")
    if not isinstance(action, str) or not action:
        return "ask_authority_missing", "an authority question names its action"
    subject = question.get("subject")
    verdict = _action_table(action)
    if verdict is None:
        return "ask_action_unknown", (
            "action %r is in neither the owner's mandate set nor the lane's "
            "table; an unknown action is refused, never released" % (action,))
    exact = [one for one in stores["holds"]
             if one.state in ("held", "active", "pending")
             and (one.scope == action or (subject and one.scope == subject))]
    owners = verdict == "owner" or bool(exact)
    claimed = question.get("owners")
    if claimed is not None and bool(claimed) is not owners:
        return "ask_fact_disagrees", (
            "question %r says owners=%r; the table and the register say %r "
            "for %r" % (question["id"], claimed, owners, action))
    if not owners:
        return {"released": action,
                "reason": "%r is the lane's action in the closed table" % (action,)}
    if not exact:
        return None
    hold = exact[0]
    source = question.get("authority_source")
    if not isinstance(source, str) or not source:
        return "ask_authority_missing", (
            "the owner's hold %r needs the owner source that recorded it"
            % (hold.hold_id,))
    try:
        stores["register"].resolve_held_action(
            hold.hold_id, True, "the ask filter found it is the owner's",
            source, at=stores.get("at") or "")
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "store_unreadable"
        return code, "the finding could not be recorded: %s" % (exc,)
    return None


def _setting_check(question, stores):
    setting = question.get("setting")
    if not isinstance(setting, dict) or not isinstance(setting.get("name"), str):
        return "ask_setting_missing", "a setting question names its setting"
    name = setting["name"]
    config = stores["config"]
    current = None
    found = False
    if isinstance(config.get("settings"), dict) and name in config["settings"]:
        current, found = config["settings"][name], True
    elif name in config:
        current, found = config[name], True
    missing = not found
    claimed = question.get("missing")
    if claimed is not None and bool(claimed) is not missing:
        return "ask_fact_disagrees", (
            "question %r says missing=%r; the config says %r"
            % (question["id"], claimed, missing))
    project = config.get("project_id") or "harness"
    if missing and project not in ("harness", "test"):
        return "ask_foreign_setting_missing", (
            "project %r: the mandatory setting %r is absent; dispatch is "
            "refused and the owner is not asked to change it" % (project, name))
    if not (setting.get("security") is True or name in SECURITY_SETTINGS):
        return None
    for field in ("new", "why"):
        if not isinstance(setting.get(field), str) or not setting[field].strip():
            return "ask_setting_missing", "the setting ask names its %s" % (field,)
    return {"setting": name, "old": current, "new": setting["new"],
            "why": setting["why"], "routed": "owner"}


def _measurement_check(question, stores):
    ruling = question.get("ruling")
    if not isinstance(ruling, dict) or not isinstance(ruling.get("id"), str):
        return "ask_ruling_missing", "a ruling question names its ruling"
    try:
        where = dict(stores.get("measurement") or {})
        measured = definitional.Definitional(
            stores["register"], **where).measure(ruling["id"])
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "store_unreadable"
        return "ask_measurement_unreadable", (
            "ruling %r cannot be measured: %s" % (ruling["id"], exc))
    results = getattr(measured, "results", None)
    if not isinstance(results, dict) or len(set(map(str, results.values()))) < 2:
        return "ask_measurement_not_discriminating", (
            "ruling %r: the measurement gives one result for every candidate"
            % (ruling["id"],))
    if question.get("by_name") is True:
        return "ask_fact_disagrees", (
            "question %r says by_name=true; the measurement's results differ"
            % (question["id"],))
    if question.get("distinct") is False:
        return "ask_fact_disagrees", (
            "question %r says distinct=false; the measurement's results differ"
            % (question["id"],))
    return None


KIND_FIELDS = {"decision": {"ruling"}, "authority": {"action"},
               "step": {"step"}, "setting": {"setting"}, "sign-in": set()}
AGENT_VERBS = ("git push", "push", "run tests", "run the suite", "commit",
               "test", "run", "verify", "review",
               "edit", "apply the patch", "run the build")
OWNER_VERBS = ("merge into main", "merge to main", "mark done", "done",
               "delete", "publish", "release", "force push",
               "admit the sprint", "waive", "change the plan",
               "change the setting", "security setting", "council")


REQUEST = re.compile(r"(?i)^(?:please\s+)?(?:shall i|may i|can you|should i|would you)")


def _text_kind(text):
    """A verb counts only as a request to act: imperative, or after please/shall I."""
    stripped = text.strip()
    tokens = _normal_words(stripped)
    requested = bool(REQUEST.match(stripped))
    if tokens and not requested:
        requested = bool(re.match(
            r"(?i)^(please\s+)?(run|push|merge|commit|edit|test|verify|review|delete|publish|apply|open|move|mark|release|force)",
            stripped))
    if not requested:
        return None
    for verb in AGENT_VERBS:
        if all(part in tokens for part in verb.split()):
            return "step"
    for verb in OWNER_VERBS:
        if all(part in tokens for part in verb.split()):
            return "setting" if "setting" in verb else "authority"
    return None


def _kind_shape(question):
    kind = question.get("kind")
    allowed = KIND_FIELDS[kind]
    for field in ("action", "step", "setting", "ruling"):
        if field in question and field not in allowed:
            right = next((name for name, fields in KIND_FIELDS.items()
                          if field in fields), "decision")
            return "ask_kind_mismatch", (
                "question %r carries %r beside kind %r; the kind that carries "
                "it is %r" % (question["id"], field, kind, right))
    found = _text_kind(question["text"])
    if found is not None and found != kind:
        return "ask_kind_mismatch", (
            "question %r reads as a %r question and is stated as %r"
            % (question["id"], found, kind))
    return None


def _question_verdict(one, stores):
    kind = one.get("kind")
    if kind not in KINDS:
        return "ask_kind_missing", "question %r states no kind" % (one["id"],)
    shape = _kind_shape(one)
    if shape is not None:
        return shape
    answered = _answered(one, stores)
    if answered is not None:
        return "ask_already_answered", (
            "question %r was answered already (%r)"
            % (one["id"], answered.get("subject") or answered.get("question_id")))
    rule_hit = _rule_check(one, stores["rules"])
    if rule_hit is not None:
        return rule_hit
    if kind == "step":
        return _step_check(one, stores)
    if kind == "authority":
        return _authority_check(one, stores)
    if kind == "setting":
        found = _setting_check(one, stores)
        return found if isinstance(found, tuple) else None
    if kind == "decision" and one.get("ruling") is not None:
        return _measurement_check(one, stores)
    if kind == "sign-in":
        return None
    return None


def filter_ask(ask, stores, *, done_module=None, command_runner=None,
               token_runner=None, record=True):
    """The one public way to a message: filter, render, record the ask."""
    ask = _object(ask, "filter", "the ask")
    if not isinstance(stores, dict) or "connection" not in stores:
        raise AskRefused("filter", "store_unreadable",
                         "the ask's facts come from a store, not from the ask")
    kind = ask.get("kind", "question")
    if kind not in ASK_KINDS:
        raise AskRefused("filter", "ask_shape", "unknown kind %r" % (kind,))
    questions = _questions(ask, "filter")
    blocker = _blocker(ask, "filter")
    if (not questions and blocker is None and not ask.get("command")
            and kind != "done"):
        raise AskRefused("filter", "ask_shape",
                         "an ask with no question, no command and no blocker")
    kept, refused, released, routed = [], [], [], []
    body = None
    if blocker is None:
        for one in questions:
            verdict = _question_verdict(one, stores)
            if isinstance(verdict, dict) and "released" in verdict:
                released.append(verdict)
                continue
            if verdict is not None:
                refused.append({"id": one["id"], "code": verdict[0],
                                "detail": verdict[1]})
                continue
            routing = None
            if one.get("kind") == "setting":
                routing = _setting_check(one, stores)
                if isinstance(routing, dict):
                    routed.append(routing)
                    one = dict(one)
                    one["text"] = (
                        "%s (setting %s: %r -> %r; why: %s)"
                        % (one["text"], routing["setting"], routing["old"],
                           routing["new"], routing["why"]))
            kept.append(one)
        if ask.get("command") not in (None, "", {}):
            owner = {"shell": stores.get("owner_shell")}
            command = owner_command(dict(ask["command"], owner=owner),
                                    stores["sources"], runner=command_runner,
                                    token_runner=token_runner)
            body = command["rendered"]
        if kind == "done":
            body = done_body(ask.get("done"), done_module)
    if not kept and blocker is None and body is None:
        return {"ask": ask, "rendered": "", "blocker": None,
                "refused": refused, "released": released, "routed": routed,
                "recorded": [], "nothing": True}
    message = _render(kept, blocker, body, ask.get("deadline"), refused)
    recorded = []
    if record and kept:
        recorded = record_ask(stores, kept, ask_id=ask.get("ask_id"))
    reminder = any(isinstance(one, dict) and one.get("repeat")
                   for one in recorded)
    return {"ask": ask, "rendered": message, "blocker": blocker,
            "refused": refused, "released": released, "routed": routed,
            "recorded": recorded, "reminder": reminder,
            "nothing": not kept and blocker is None and body is None}


def done_body(done, done_module=None):
    """S6's Done body, called and never copied."""
    if not isinstance(done, dict):
        raise AskRefused("filter", "ask_shape",
                         "a Done ask carries ticket, record, verdict, items")
    if done_module is None:
        import done_ask as done_module                    # noqa: F811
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


# -- the owner's command (W3) ----------------------------------------------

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
$texts = @($tokens | ForEach-Object { $_.Text })
ConvertTo-Json -Compress -InputObject $texts
"""


def _powershell(text):
    """Parse only; return the parser's token texts. Never runs the text."""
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
    try:
        tokens = json.loads(done.stdout or "[]")
    except ValueError:
        raise AskRefused("owner_command", "command_unparsed",
                         "the parser's token answer is not JSON") from None
    return [str(one) for one in (tokens if isinstance(tokens, list) else [tokens])]


def _identifier(text):
    if not isinstance(text, str) or not text:
        return False
    if text.startswith("-") or text.startswith("$"):
        return False
    return bool(URLISH.search(text) or PATHISH.search(text)
                or TICKETISH.match(text) or BRANCHISH.match(text)
                or SLUGISH.match(text))


def _resolve(sources, spec):
    if not isinstance(spec, dict):
        return None
    kind, key = spec.get("kind"), spec.get("key")
    if kind not in ("git_remote", "config", "ledger"):
        return None
    if not isinstance(key, str) or not key:
        return None
    part = sources.get(kind)
    return part.get(key) if isinstance(part, dict) else None


def owner_command(command, sources, *, runner=None, token_runner=None):
    """Render only when the shell, the tokens and the parser all agree."""
    command = _object(command, "owner_command", "the command")
    if "rendered" in command:
        raise AskRefused("owner_command", "command_unsourced",
                         "a pre-rendered command is not accepted; the filter "
                         "renders it")
    owner = command.get("owner") or {}
    shell = owner.get("shell") if isinstance(owner, dict) else None
    if shell not in ("powershell", "cmd"):
        raise AskRefused("owner_command", "command_shell_unknown",
                         "the owner's shell is not recorded (%r); the "
                         "environment does not prove it" % (shell,))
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
                "token %r carries a typed value with no readable source (%r)"
                % (name, token.get("source")))
        if str(actual) != value:
            raise AskRefused(
                "owner_command", "command_unsourced",
                "token %r does not match its source %r" % (name,
                                                           token.get("source")))
        values[name] = value
    unresolved = [name for name in PLACEHOLDER.findall(template)
                  if name not in values]
    if unresolved:
        raise AskRefused("owner_command", "command_unsourced",
                         "template placeholder %r has no sourced token"
                         % (unresolved[0],))
    text = PLACEHOLDER.sub(lambda match: values[match.group(1)], template)
    if PLACEHOLDER.search(text):
        raise AskRefused("owner_command", "command_unsourced",
                         "an unresolved placeholder survives rendering")
    if shell == "powershell":
        for pattern in CMD_SYNTAX:
            if pattern.search(text):
                raise AskRefused("owner_command", "command_cmd_syntax",
                                 "the owner's shell is PowerShell and the "
                                 "command carries cmd.exe syntax")
        parse = token_runner or runner or _powershell
        tokens_out = parse(text)
        if tokens_out is True:
            tokens_out = []
    else:
        for marker in ("$(", "|", ">&"):
            if marker in text:
                raise AskRefused("owner_command", "command_cmd_syntax",
                                 "the owner's shell is cmd and the command "
                                 "carries PowerShell syntax (%r)" % (marker,))
        tokens_out = re.findall(r'"[^"]*"|\S+', text)
        tokens_out = [one.strip('"') for one in tokens_out]
    for token in tokens_out:
        if re.match(r"^[A-Z][a-zA-Z]+-[A-Z][a-zA-Z]+$", token) and \
                shell == "cmd":
            raise AskRefused(
                "owner_command", "command_cmd_syntax",
                "the owner's shell is cmd and %r is a PowerShell cmdlet"
                % (token,))
        value = token
        if token.startswith("-") and "=" in token:
            value = token.split("=", 1)[1]
        if _identifier(token) and token not in values.values():
            raise AskRefused(
                "owner_command", "command_unsourced",
                "the command carries the identifier %r, which is typed in the "
                "template and read from no source" % (token,))
        if value != token and _identifier(value) and value not in values.values():
            raise AskRefused(
                "owner_command", "command_unsourced",
                "the option value %r is typed in the template and read from no "
                "source" % (value,))
    command["rendered"] = text
    command["owner"] = owner
    return command


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ask")
    sub = parser.add_subparsers(dest="verb", required=True)
    filt = sub.add_parser("filter")
    filt.add_argument("--state", required=True)
    filt.add_argument("--ask", required=True)
    filt.add_argument("--config")
    filt.add_argument("--repo")
    filt.add_argument("--db")
    check = sub.add_parser("check")
    check.add_argument("--ask", required=True)
    args = parser.parse_args(argv)
    try:
        raw = Path(args.ask).read_text(encoding="utf-8")
        ask = json.loads(raw)
        if args.verb == "check":
            _questions(ask, "check")
            _blocker(ask, "check")
            answer = {"ok": True, "shape": "valid"}
            print(json.dumps(answer, sort_keys=True))
            return 0
        stores = stores_context(args.state, args.config, args.repo, db_path=args.db)
        answer = filter_ask(ask, stores)
        answer.pop("ask", None)
        answer["ok"] = True
        print(json.dumps(answer, sort_keys=True, default=str))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "ask_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)},
                         sort_keys=True))
        return 1
    except AskRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
