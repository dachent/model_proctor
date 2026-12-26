#!/usr/bin/env python3
"""standing_rules — the per-turn canary: the register's rules, and the language
(GOV-5, CTL-7, OM1-19).

Two jobs, both on every turn:

1. **render the standing rules** in force, from the CTL-7 register that
   `core/rule_register.py` already loads. This module writes no second register.
2. **check the turn's output language** against the standing rule (default
   English only). A mismatch **halts that turn's output** and is counted as a
   model fault; the next turn starts clean.

What is not a foreign turn: a foreign word, a name, or a quoted output inside
English prose. Quoted spans and code spans are removed before the language is
read, so `the log said "Danke schön"` is English. A short turn (under six
words) is not decided; it is reported `unknown` and does not halt.

Detection is deliberately plain and stdlib-only: a non-Latin script has to
carry a real share of the letters (three words' worth), and a Latin sentence
has to miss the English function words across at least six words. That is
enough to halt a foreign paragraph and not enough to halt a borrowed noun.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/standing_rules.py rules --register <repo-root>
  python packages/arguspilot/standing_rules.py check --turn <turn.txt>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent),
              str(Path(__file__).resolve().parent / "gov")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import rule_register  # noqa: E402
import clock  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "StandingRules"
CONTROLS = ("ctl-s9-language-halt",)
SCHEMA = "bvh.standing-rules/1"
#: The governed project's register, read at the target's base (CTL-7).
REGISTER_PATH = "docs/controls/rule-register.json"
DEFAULT_LANGUAGES = ("en",)
HALT = "OUTPUT HALTED"
FAULT = "model_fault"
#: English function words. A Latin sentence without them, across six words or
#: more, is not English for this canary's purpose.
ENGLISH = set("""a about after all also am an and any are as at be because been
before but by can could did do does for from had has have he her here him his how
i if in into is it its just like may me more most my no not of on one only or
other our out over said same she should so some such than that the their them
then there these they this those to two up very was we were what when where which
while who will with would you your""".split())
#: Function words for three Latin languages a turn is likely to arrive in. The
#: canary names the language only to say whether the policy allows it.
LATIN = {
    "de": set("""der die das den dem des ein eine einer eines und oder ist sind
war nicht kein keine mit fuer für von vom zu zum zur sich auf aus bei im in als
auch nach vor ueber über unter zwischen wird werden hat haben alle""".split()),
    "fr": set("""le la les un une des du de et est sont pas dans pour que qui
sur avec au aux ce cette il elle ils elles nous vous se son sa ses plus mais
ou ne""".split()),
    "es": set("""el la los las un una unos unas de del y o es son no en que por
para con se su sus al lo como mas más pero""".split()),
}
#: Dutch shares function words with de/fr/es; when it is the best Latin match it
#: is reported `other`, never a confident language (the lead's ruling).
OTHER_LATIN = {"nl": set("""de het een en van is zijn niet met voor op dat die
wordt er ook maar bij naar dan wel geen nog""".split())}
#: A token that is a path, URL, code, flag or identifier is taken out before the
#: language is read: `C:\\drop\\file.txt` is not a foreign word.
CODE_SPAN = (re.compile(r"```.*?```", re.S), re.compile(r"`[^`\n]*`"),
             re.compile(r"\S*[\\/]\S*"), re.compile(r"\S+://\S+"),
             re.compile(r"\b[A-Z][A-Z0-9]{1,9}-[0-9]{1,6}\b"),
             re.compile(r"\S*_\S*"), re.compile(r"--?[A-Za-z][\w-]*"),
             re.compile(r"\b[A-Za-z]+[0-9][A-Za-z0-9]*\b"))
QUOTED = (re.compile(r'"[^"\n]*"'), re.compile(r"'[^'\n]*'"),
          re.compile(r"`[^`\n]*`"), re.compile(r"“[^”\n]*”"),
          re.compile(r"‘[^’\n]*’"))
SCRIPTS = (("cyrillic", r"[\u0400-\u04ff]"),
           ("greek", r"[\u0370-\u03ff]"),
           ("hebrew", r"[\u0590-\u05ff]"),
           ("arabic", r"[\u0600-\u06ff]"),
           ("han", r"[\u4e00-\u9fff]"),
           ("kana", r"[\u3040-\u30ff]"),
           ("hangul", r"[\uac00-\ud7af]"),
           ("devanagari", r"[\u0900-\u097f]"),
           ("thai", r"[\u0e00-\u0e7f]"))
LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


class RuleRefused(RuntimeError):
    """One typed refusal; `code` is `rules_unreadable` or `rules_shape`."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def rule_conflicts(rules):
    """Two active rules that pin one key to two values (CTL-7)."""
    problems = []
    seen = {}
    for rule in rules or ():
        if not isinstance(rule, dict):
            continue
        key = rule.get("config_key")
        if not key:
            continue
        value = rule.get("required_value")
        if key in seen and seen[key] != value:
            problems.append({"id": rule.get("id"), "code": "rule_conflict",
                             "detail": "%r is pinned to two values" % (key,)})
        else:
            seen[key] = value
    return problems


def _loaded(document, rules, policy):
    """The one reading of a register document and its rules (no second list)."""
    if policy is None and isinstance(document, dict):
        policy = document.get("policy")
    if policy is None:
        policy = {"languages": list(DEFAULT_LANGUAGES),
                  "source": "CTL-7 default"}
    if not isinstance(policy, dict):
        raise RuleRefused("load", "rules_shape", "the policy is an object")
    languages = policy.get("languages", list(DEFAULT_LANGUAGES))
    if (not isinstance(languages, (list, tuple)) or not languages
            or not all(isinstance(one, str) and one for one in languages)):
        raise RuleRefused("load", "rules_shape",
                          "policy.languages is a non-empty list of codes")
    problems = rule_conflicts(rules)
    if problems:
        raise RuleRefused("load", "rules_conflict",
                          "%d conflicting rule(s)" % len(problems))
    return {"rules": list(rules or []), "policy": dict(policy),
            "languages": list(languages)}


def load_rules(root, policy=None):
    """A register read from a folder (the CLI's path): refused, never empty.

    The governed project's register is read at its base through the code host
    (`read` below); a module's own repository is never the default here.
    """
    if root is None:
        raise RuleRefused("load", "rules_shape",
                          "no register named; the governed project's is read "
                          "at its base, never a module's own repository")
    try:
        loaded = rule_register.load(root)
    except rule_register.RuleRefused as exc:
        raise RuleRefused("load", exc.code, exc.detail or str(exc)) from None
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "rules_unreadable"
        raise RuleRefused("load", code, str(exc)) from None
    if isinstance(loaded, tuple):
        document, rules = loaded
    elif isinstance(loaded, dict):
        document, rules = loaded, loaded.get("rules")
    else:
        document, rules = {}, loaded
    return _loaded(document, rules, policy)


def load_text(text, source, policy=None):
    """The governed project's register, read from the text at its base."""
    try:
        document, rules = rule_register.load_text(text, source)
    except rule_register.RuleRefused as exc:
        raise RuleRefused("load", exc.code, exc.detail or str(exc)) from None
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "rules_unreadable"
        raise RuleRefused("load", code, str(exc)) from None
    return _loaded(document, rules, policy)


def render(loaded=None, *, governor=None, target=None, root=None,
           languages=None, policy=None):
    """The standing rules in force, one numbered line each — the start's canary.

    `governor` and `target` render the read this tick made for that target's
    base (the start's order text calls it that way); `loaded` is what
    `load_rules`/`load_text` answered (a dict, or a bare rules list); `root`
    reads a folder. A project with no register renders the LANGUAGE line only;
    a refused or unknown read is raised, never rendered as an empty block.
    """
    if governor is not None and target is not None:
        body = body_for(governor, target)
        if body is None:
            raise RuleRefused("render", "rules_unknown",
                              "no register was read for this target's base")
        if body.get("state") == "none":
            return _language_text(body.get("languages"), body.get("policy"))
        if body.get("state") != "ok":
            raise RuleRefused("render", body.get("code") or "rules_conflict",
                              body.get("detail"))
        loaded = body
    if loaded is None:
        if root is None:
            raise RuleRefused("render", "rules_shape",
                              "no register named; render a target's own read")
        loaded = load_rules(root)
    if isinstance(loaded, dict):
        if loaded.get("state") not in (None, "ok"):
            raise RuleRefused("render", loaded.get("code") or "rules_conflict",
                              loaded.get("detail"))
        if languages is None:
            languages = loaded.get("languages")
        if policy is None:
            policy = loaded.get("policy")
        rules = loaded.get("rules")
    else:
        rules = loaded
    languages = list(languages or DEFAULT_LANGUAGES)
    if not isinstance(rules, list):
        raise RuleRefused("render", "rules_shape", "rules is a list")
    body_lines = []
    for number, rule in enumerate(rules, 1):
        if isinstance(rule, dict):
            text = rule.get("text") or rule.get("id")
        else:
            text = rule
        if not isinstance(text, str) or not text.strip():
            raise RuleRefused("render", "rules_shape",
                              "rule %d has no text" % (number,))
        body_lines.append("%d. %s" % (number, text))
    lines = (["STANDING RULES"] + body_lines) if body_lines else []
    lines.append(_language_text(languages, policy).rstrip("\n"))
    return "\n".join(lines) + "\n"


def _language_text(languages, policy):
    """The LANGUAGE line, alone when the project has no register."""
    languages = list(languages or DEFAULT_LANGUAGES)
    source = (policy or {}).get("source") or "CTL-7"
    return "LANGUAGE: %s only (from %s)\n" % (", ".join(languages), source)


def _bare(text):
    for pattern in QUOTED:
        text = pattern.sub(" ", text)
    for pattern in CODE_SPAN:
        text = pattern.sub(" ", text)
    return text


def detect_language(text):
    """`en`, a foreign code, or `unknown`; only positive evidence names one."""
    if not isinstance(text, str):
        raise RuleRefused("check", "rules_shape", "the turn is text")
    bare = _bare(text)
    letters = LETTER.findall(bare)
    if not letters:
        return "unknown"
    for name, pattern in SCRIPTS:
        found = re.findall(pattern, bare)
        if len(found) >= 8 and len(found) / float(len(letters)) >= 0.30:
            return name
    words = [word.lower() for word in WORD.findall(bare)]
    if len(words) < 3:
        return "unknown"
    english = sum(1 for word in words if word in ENGLISH) / float(len(words))
    best, best_hits = "unknown", 0
    for code, markers in LATIN.items():
        found = sum(1 for word in words if word in markers)
        if found > best_hits:
            best, best_hits = code, found
    other = sum(1 for word in words
                if any(word in markers for markers in OTHER_LATIN.values()))
    if (other >= 3 and other / float(len(words)) >= 0.20 and english < 0.5
            and other >= best_hits):
        return "other"
    if (best_hits >= 3 and best_hits / float(len(words)) >= 0.20
            and english < 0.5):
        return best
    if english >= 0.10:
        return "en"
    if best_hits >= 2 and best_hits / float(len(words)) >= 0.10:
        return best
    if other >= 2 and other / float(len(words)) >= 0.10:
        return "other"
    return "unknown"


def check_turn(text, *, languages=None, counter=None, turn_id=""):
    """Halt a turn whose output language is not allowed; count a model fault."""
    languages = list(languages or DEFAULT_LANGUAGES)
    language = detect_language(text)
    foreign = language not in ("en", "unknown") and language not in languages
    if language == "en" and "en" not in languages:
        foreign = True
    answer = {"schema": SCHEMA, "turn": turn_id, "language": language,
              "allowed": languages, "halt": bool(foreign), "fault": None,
              "counted": False}
    if foreign:
        answer["fault"] = FAULT
        answer["counted"] = True
        if isinstance(counter, dict):
            counter[FAULT] = counter.get(FAULT, 0) + 1
    return answer


def render_turn(text, *, languages=None, counter=None, turn_id=""):
    """The turn's output, or the halt notice that replaces it."""
    verdict = check_turn(text, languages=languages, counter=counter,
                         turn_id=turn_id)
    if not verdict["halt"]:
        return text
    return ("%s: the turn's output language is %r and the standing rule allows "
            "%s; counted as a model fault (%s)\n"
            % (HALT, verdict["language"], ", ".join(verdict["allowed"]),
               verdict["fault"]))


def base_of(target):
    """A target's base ref (a parsed target or the raw config document)."""
    if target is None:
        return None
    if isinstance(target, dict):
        value = target.get("base_ref")
    else:
        value = getattr(target, "base_ref", None)
    return value if isinstance(value, str) and value.strip() else None


def target_for(governor, lane):
    """The target document a lane belongs to, for a turn's language check."""
    for document in getattr(governor, "targets", ()) or ():
        if isinstance(document, dict) and str(document.get("lane")) == str(lane):
            return document
    return None


def body_for(governor, target):
    """The read this tick made for the target's base, or None."""
    base = base_of(target)
    standing = getattr(governor, "standing", None)
    if not base or not isinstance(standing, dict):
        return None
    return standing.get(base)


def read(governor, report=None, at=None):
    """Read each target's register **at its base**, once per base, this tick.

    The register is the governed project's: `read_blob` at the target's
    `base_ref` through the code host, never a module's own repository and never
    a checkout a lane could have edited. The answer is kept per base on
    `governor.standing`, so one project's bad register does not stop another's
    start. A refused register pages once; an unreadable base refuses its starts
    by name; a project with no register is `none` and starts under English.
    """
    code_host = getattr(governor, "code_host", None)
    bases = []
    for document in getattr(governor, "targets", ()) or ():
        if not isinstance(document, dict):
            continue
        base = base_of(document)
        if base and base not in bases:
            bases.append(base)
    standing = {}
    cache = _register_cache(governor)
    for base in bases:
        head = None
        try:
            head = code_host.read_head(base) if code_host is not None else None
        except Exception:                       # noqa: BLE001 - the read names it
            head = None
        key = (str(base), str(head)) if head else None
        body = cache.get(key) if (cache is not None and key is not None) else None
        if body is None:
            body = _read_base(code_host, base, head=head)
            # only a register that was READ is kept: a failed read is asked again
            if cache is not None and key is not None \
                    and body.get("state") != "unknown":
                cache[key] = body
        if body["state"] == "refused":
            _page_refusal(governor, report, base, body, at)
        elif body["state"] == "unknown":
            # READ7-B finding 3: an unreadable register stops every start by
            # name and pages once when it lasts more than one tick
            _page_unread(governor, report, base, body, at)
        else:
            _read_again(governor, base, at)
        standing[base] = body
    governor.standing = standing
    states = {body["state"] for body in standing.values()}
    if "refused" in states:
        summary = "refused"
    elif "unknown" in states:
        summary = "unknown"
    elif "ok" in states:
        summary = "ok"
    elif "none" in states:
        summary = "none"
    else:
        summary = "ok"
    return {"bases": standing, "state": summary}


def _register_cache(governor):
    """This **process's** register reads, by (base, head sha), for what was read.

    What it is for, and nothing more: one tick asks the same base several times
    (one read per target that shares it), and a long-running caller — the alarm,
    `status`, a governor kept alive across ticks — asks again on later ticks. For
    them, a head already read is not read again: a head is a commit, so it cannot
    carry another register, and an unchanged head costs only the head read.

    The **scheduled tick is a process of its own**, so this cache buys it nothing
    between ticks; and a read that failed (`unknown`) is never kept — the next
    ask is a real read.
    """
    holder = getattr(governor, "_standing_by_head", None)
    if not isinstance(holder, dict):
        holder = {}
        try:
            governor._standing_by_head = holder
        except Exception:                         # noqa: BLE001 - a viewer object
            return None
    return holder


def _read_base(code_host, base, head=None):
    """One base's register: readable base + no file = none; else the read."""
    empty = {"rules": [], "languages": list(DEFAULT_LANGUAGES),
             "policy": None, "canary": None, "register": REGISTER_PATH}
    if code_host is None:
        return dict(empty, state="unknown", code=ifc.ADAPTER_UNKNOWN,
                    detail="the governor has no code host to read %r" % (base,))
    if not head:
        try:
            head = code_host.read_head(base)
        except Exception as exc:                    # noqa: BLE001
            return dict(empty, state="unknown",
                        code=getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN,
                        detail="the base %r cannot be read: %s"
                               % (base, str(exc)[:200]))
    try:
        raw = code_host.read_blob(base, REGISTER_PATH)
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or ifc.ADAPTER_UNKNOWN
        if getattr(exc, "not_found", False):
            # the platform stated the absence (a 404) for a readable ref: the
            # project has no register. Anything else is an unreadable host,
            # even though the contract's code for both is ADAPTER_UNKNOWN.
            source = "no register at %s" % base
            return dict(empty, state="none", code=None,
                        detail="no %s at %r" % (REGISTER_PATH, base),
                        policy={"languages": list(DEFAULT_LANGUAGES),
                                "source": source},
                        canary=_language_text(DEFAULT_LANGUAGES,
                                              {"source": source}))
        return dict(empty, state="unknown", code=code,
                    detail="the register at %r cannot be read: %s"
                           % (base, str(exc)[:200]))
    source = "%s@%s" % (REGISTER_PATH, base)
    try:
        text = (raw.decode("utf-8") if isinstance(raw, (bytes, bytearray))
                else str(raw))
    except UnicodeDecodeError as exc:
        return dict(empty, state="refused", code="rules_shape",
                    detail="%s is not UTF-8: %s" % (source, exc))
    try:
        loaded = load_text(text, source)
    except RuleRefused as exc:
        return dict(empty, state="refused", code=exc.code, detail=exc.detail)
    return {"state": "ok", "code": None, "detail": None,
            "rules": list(loaded["rules"]),
            "languages": list(loaded["languages"]),
            "policy": dict(loaded["policy"]),
            "canary": render(loaded), "register": REGISTER_PATH}


def languages_of(governor, target=None):
    """The languages a turn is checked against: its target's register, or English."""
    body = body_for(governor, target)
    if isinstance(body, dict) and body.get("state") == "ok":
        values = body.get("languages")
        if isinstance(values, (list, tuple)) and values:
            return list(values)
    return list(DEFAULT_LANGUAGES)


def refuse(governor, target):
    """A start's refusal when its base's register is refused or unknown."""
    body = body_for(governor, target)
    if not isinstance(body, dict) or body.get("state") not in ("refused",
                                                               "unknown"):
        return None
    return {"target": getattr(target, "key", None), "state": "refused",
            "lane": getattr(target, "lane", None),
            "code": body.get("code") or "rules_conflict",
            "detail": ("the project's rule register at %r is %s, so nothing "
                       "starts: %s"
                       % (base_of(target), body.get("state"),
                          (body.get("detail") or "")[:300]))}


def _page_refusal(governor, report, base, body, at):
    """One page per base and condition; the ledger's key is what dedupes it."""
    if report is None:
        return None
    import dispatch
    return dispatch.page_condition(
        governor, report, "standing_rules_refused",
        [("base", base), ("code", body.get("code") or "rules_conflict"),
         ("detail", (body.get("detail") or "")[:160])],
        "The standing-rules register at %r cannot be read (%s): %s. No lane "
        "whose target is based at %r starts under it (CTL-7)."
        % (base, body.get("code"), body.get("detail") or "", base), at)


UNREAD_ENTITY = "rules_unread"


def _unread_ticks(governor, base, at):
    """How many ticks this base's register has been unread, from the ledger."""
    conn = governor.store().connection()
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? AND "
                       "entity_id=? ORDER BY seq DESC LIMIT 1",
                       (UNREAD_ENTITY, base)).fetchone()
    last = {}
    if row is not None:
        try:
            last = json.loads(row[0] or "{}")
        except ValueError:
            last = {}
    if last.get("state") != "unread":
        count = 1
    else:
        count = int(last.get("ticks") or 0) + 1
    store = governor.store()
    store.append(conn, ifc.Event(
        event_id="rules_unread:%s:%d" % (base, count), kind="note",
        entity_type=UNREAD_ENTITY, entity_id=base, at=clock.now(at),
        payload={"state": "unread", "ticks": count, "at": at}),
        store.current_revision(conn, UNREAD_ENTITY, base))
    return count


def _read_again(governor, base, at=""):
    """A readable register ends the unread episode, once."""
    conn = governor.store().connection()
    row = conn.execute("SELECT payload FROM events WHERE entity_type=? AND "
                       "entity_id=? ORDER BY seq DESC LIMIT 1",
                       (UNREAD_ENTITY, base)).fetchone()
    if row is None:
        return None
    try:
        last = json.loads(row[0] or "{}")
    except ValueError:
        return None
    if last.get("state") != "unread":
        return None
    store = governor.store()
    store.append(conn, ifc.Event(
        event_id="rules_unread:%s:read:%s" % (base, at or clock.now(at)),
        kind="note", entity_type=UNREAD_ENTITY, entity_id=base,
        at=clock.now(at), payload={"state": "read", "at": at}),
        store.current_revision(conn, UNREAD_ENTITY, base))
    return True


def _page_unread(governor, report, base, body, at):
    """One page per unread episode, after it has lasted more than one tick (CTL-7)."""
    if report is None:
        return None
    import dispatch
    ticks = _unread_ticks(governor, base, at)
    if ticks < 2:
        return None
    return dispatch.page_condition(
        governor, report, "rule_register_unread",
        [("base", base), ("code", body.get("code") or "adapter_unknown")],
        "The standing-rules register at %r has not been readable for %d tick(s) "
        "(%s): no lane based at %r starts under it, and nothing checks a turn's "
        "language for those lanes until the host answers (GOV-5, CTL-7)."
        % (base, ticks, body.get("detail") or body.get("code"), base), at)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="standing_rules")
    sub = parser.add_subparsers(dest="verb", required=True)
    rules = sub.add_parser("rules")
    rules.add_argument("--register")
    check = sub.add_parser("check")
    check.add_argument("--turn", required=True)
    args = parser.parse_args(argv)
    try:
        if args.verb == "rules":
            loaded = load_rules(args.register)
            print(render(loaded["rules"], languages=loaded["languages"],
                         policy=loaded["policy"]), end="")
            return 0
        text = Path(args.turn).read_text(encoding="utf-8")
        answer = check_turn(text, turn_id=str(args.turn))
        answer["ok"] = True
        if answer["halt"]:
            answer["code"] = answer["fault"]
            print(json.dumps(answer, sort_keys=True))
            return 1
        print(json.dumps(answer, sort_keys=True))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "rules_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)},
                         sort_keys=True))
        return 1
    except RuleRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
