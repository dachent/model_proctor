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
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import rule_register  # noqa: E402

INTERFACE = "StandingRules"
CONTROLS = ("ctl-s9-language-halt",)
SCHEMA = "bvh.standing-rules/1"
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


def load_rules(root=None, policy=None):
    """The register's rules and the language policy; refused, never empty.

    `root` defaults to the repository this module ships in — the register the
    root file indexes (CTL-7), never a second one. The project's languages are
    the register document's own `policy` (its `languages` list), and two active
    rules that pin one key to two values are `rules_conflict`.
    """
    root = str(_REPO) if root is None else root
    rules = []
    document = {}
    try:
        loaded = rule_register.load(root)
    except Exception as exc:                        # noqa: BLE001
        code = getattr(exc, "code", None) or "rules_unreadable"
        raise RuleRefused("load", code, str(exc)) from None
    if isinstance(loaded, tuple):
        document, rules = loaded
    elif isinstance(loaded, dict):
        document = loaded
        rules = loaded.get("rules")
    else:
        rules = loaded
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


def render(loaded=None, *, root=None, languages=None, policy=None):
    """The standing rules in force, one numbered line each — the start's canary.

    `loaded` is what `load_rules` (or a tick's `read`) answered: the dict with
    `rules`, `languages` and `policy`, or a bare rules list. With nothing passed
    it reads the register under `root` (the shipped repository by default). A
    refused read is raised, never rendered as an empty block.
    """
    if loaded is None:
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
    lines = ["STANDING RULES"]
    for number, rule in enumerate(rules, 1):
        if isinstance(rule, dict):
            text = rule.get("text") or rule.get("id")
        else:
            text = rule
        if not isinstance(text, str) or not text.strip():
            raise RuleRefused("render", "rules_shape",
                              "rule %d has no text" % (number,))
        lines.append("%d. %s" % (number, text))
    source = (policy or {}).get("source") or "CTL-7"
    lines.append("LANGUAGE: %s only (from %s)"
                 % (", ".join(languages), source))
    return "\n".join(lines) + "\n"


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


def read(governor, report=None, at=None, root=None):
    """Read the project's register once for this tick (GOV-5, CTL-7).

    A register that cannot be read, or whose active rules conflict, is a named
    refusal of every start and one page — never a silent English default. The
    answer is kept on `governor.standing`, where the dispatch's gate, the turn
    check and the start's order text read it.
    """
    config = getattr(governor, "config", None) or {}
    root = root or config.get("register") or str(_REPO)
    try:
        loaded = load_rules(root)
    except RuleRefused as exc:
        body = {"state": "refused", "code": exc.code, "detail": exc.detail,
                "languages": list(DEFAULT_LANGUAGES), "rules": [],
                "policy": None, "canary": None, "register": str(root)}
        _page_refusal(governor, report, exc, at)
    else:
        body = {"state": "ok", "code": None, "detail": None,
                "languages": list(loaded["languages"]),
                "rules": list(loaded["rules"]),
                "policy": dict(loaded["policy"]),
                "canary": render(loaded), "register": str(root)}
    governor.standing = body
    return body


def languages_of(governor):
    """The languages a turn is checked against: the register's, or English."""
    body = getattr(governor, "standing", None)
    if isinstance(body, dict) and body.get("state") == "ok":
        values = body.get("languages")
        if isinstance(values, (list, tuple)) and values:
            return list(values)
    return list(DEFAULT_LANGUAGES)


def refuse(governor, target):
    """A start's refusal when the register is bad or conflicting, else None."""
    body = getattr(governor, "standing", None)
    if not isinstance(body, dict) or body.get("state") in (None, "ok"):
        return None
    return {"target": getattr(target, "key", None), "state": "refused",
            "lane": getattr(target, "lane", None),
            "code": body.get("code") or "rules_conflict",
            "detail": ("the project's rule register is %s, so nothing starts: %s"
                       % (body.get("code"),
                          (body.get("detail") or "")[:300]))}


def _page_refusal(governor, report, exc, at):
    """One page per refusal condition; the ledger's key is what dedupes it."""
    if report is None:
        return None
    import dispatch
    return dispatch.page_condition(
        governor, report, "standing_rules_refused",
        [("code", exc.code), ("detail", (exc.detail or "")[:160])],
        "The project's standing-rules register cannot be read (%s): %s. No "
        "lane starts under a register nobody can read (CTL-7)."
        % (exc.code, exc.detail or ""), at)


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
