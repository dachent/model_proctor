#!/usr/bin/env python3
"""project_config — CFG-1: one versioned project config, one validator.

The shape is `contracts/project-config.schema.json` and this module is its
validator. The repo is stdlib-only, so the schema file documents the shape and
this module enforces it; the tests check the file's claims against behaviour.

What the second review's rulings put here (2026-12-24):

  * **States are the project's own words** (R1): `tracker.statuses` is
    `workable`, `done` and `held`, each a closed list, workable and done never
    empty, no text in two lists, compared exactly. Nothing here guesses a status.
  * **One link meaning** (R2): `TicketView.dependencies` always means "must be
    complete first"; the adapter normalises. `tracker.blocks_link` names which
    link of the tracker, in which direction, the adapter reads, and
    `adapter_link(config)` is the one public function an adapter calls.
  * **Keys are the provider's** (R5): one closed table of patterns per kind,
    matched with `fullmatch`, and a refusal names a key only when it can be
    printed safely.
  * **Secrets are refused before anything else looks at the config** (R10): every
    text is checked for URL user info, credential-shaped query or argument values
    and the scan engine's own patterns, and a refusal names the field's path and
    never the value. Every refusal in this module prints paths, not values.
  * **A validated config is a value only this module makes** (`Validated`), so
    `readiness.scan` can take one and no caller can hand it a dict shaped by hand.

`data_policy` is validated by `interfaces.validate_data_policy`, which is
`scan_engine.validate_policy`: the config and an outbound write read the same
object through the same call (STO-7).

Stdlib only, Python 3.10.

CLI:
  python core/project_config.py --config <path>
"""
import argparse
import copy
import json
import math
import os
import re
import sys

# 54: a command run inside a project writes nothing into it — set before the
# first harness module is imported, or the import itself leaves __pycache__.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

import types

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_PKG = os.path.join(os.path.dirname(_HERE), "packages", "arguspilot")
if _PKG not in sys.path:
    sys.path.insert(0, _PKG)

import decisions  # noqa: E402
import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import scan_engine  # noqa: E402
import timeout_stack  # noqa: E402

SCHEMA = "bvh.project-config/v1"
SCHEMA_FILE = os.path.join(os.path.dirname(_HERE), "contracts",
                           "project-config.schema.json")
INTERFACE = "ProjectConfig"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-cfg-1-project-config",)

TOP_KEYS = ("schema", "project_id", "tracker", "code", "selection", "plan_home",
            "verification", "publish", "settings", "policy", "data_policy",
            "owner_shell", "agent_tools", "owner_only_steps", "path_classes")
#: What the ask filter (S9) reads: the shell the owner types in, what the agent
#: can do itself, and the steps only the owner can take. All optional.
OWNER_SHELLS = ("powershell", "cmd")
TRACKER_KEYS = ("kind", "url", "project", "owner", "statuses", "states",
                "blocks_link", "blocker_wait")
CODE_KEYS = ("host", "repo", "default_branch", "owner")
SELECTION_KEYS = ("keys", "epic", "milestone")
PLAN_HOME_KEYS = ("kind", "allowed_authors")
PLAN_HOME_KINDS = ("comment",)
VERIFICATION_KEYS = ("trusted_commands", "verify_timeout_s",
                     "stagnation_threshold", "max_dispatches",
                     "dispatch_timeout_s", "grace_s", "lanes")
PUBLISH_KEYS = ("auto_publish_generated", "credential_profile")
SETTINGS_KEYS = ("release_refs", "not_wanted")
STATUS_KEYS = ("workable", "done", "held")

TRACKER_KINDS = ("jira", "bitbucket", "github", "fixture")

# R5: the key's shape per tracker kind, in one closed table, matched with
# fullmatch. The **alphabet** is the one source (r40): a Jira (and fixture) key is
# an uppercase letter followed by letters, digits and underscores; Bitbucket and
# GitHub number their issues plainly. **No length**: Jira's own key length is the
# administrator's (2-10 by default, longer when a project declares it), and every
# reader here either refuses something (a smart commit, a foreign key, a config
# row) or validates a key -- both must be at least as wide as the platform, so a
# bound in this table would refuse a key the platform processes.
#: The kinds whose keys carry their project's own prefix (`PROJ-1`, `DEMO-7`).
PREFIXED_KINDS = ("jira", "fixture")

KEY_ALPHABET = {
    "jira": r"[A-Z][A-Z0-9_]*",
    "fixture": r"[A-Z][A-Z0-9_]*",
    "bitbucket": r"[0-9]+",
    "github": r"[0-9]+",
}

KEY_PATTERNS = {
    "jira": KEY_ALPHABET["jira"] + r"-[0-9]+",
    "fixture": KEY_ALPHABET["fixture"] + r"-[0-9]+",
    "bitbucket": KEY_ALPHABET["bitbucket"],
    "github": KEY_ALPHABET["github"],
}

NAME_PATTERN = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*")
AUTHOR_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:-]*")
URL_PATTERN = re.compile(r"https?://[^/@\s:]+(?::[0-9]+)?(?:/[^\s@]*)?")
REPO_PATTERN = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
# A query or an argument that carries a credential by its name (R10).
# R10/Q5: the words a flag or a NAME=value that carries a credential has in it.
SECRET_WORDS = ("password", "passwd", "secret", "token", "api", "access",
                "key", "apikey", "credential", "auth")
# A URL query name that carries a credential: one closed list.
SECRET_QUERY = ("token", "private_token", "access_token", "auth", "sig",
                "signature", "key", "api_key", "apikey", "x-amz-signature")
SECRET_FLAG = re.compile(r"(?i)--([A-Za-z0-9_\-]+)(?:=|\s+)(\S+)")
SECRET_ENV = re.compile(r"(?:^|[^A-Za-z0-9_])([A-Za-z0-9_]+)=(\S+)")
SECRET_URL = re.compile(r"[?&]([A-Za-z0-9_\-]+)=([^&\s]+)")

# A24/R2: the link names this harness knows and the direction each carries for
# the adapter. `inward` means "the linked key must be complete first" already;
# `outward` means the tracker words it from the other side and the adapter
# reverses it. Readiness never uses this: it only ever sees dependencies.
ADAPTER_LINKS = {
    "is blocked by": {"name": "is blocked by", "direction": "inward"},
    "blocks": {"name": "blocks", "direction": "outward"},
}

FLOORS = {
    "verify_timeout_s": timeout_stack.DEFAULT_VERIFY_TIMEOUT_S,
    "stagnation_threshold": decisions.STAGNATION_THRESHOLD,
    "max_dispatches": decisions.DEFAULT_MAX_DISPATCHES,
}
MAX_TIMEOUT_S = 86400.0
MAX_DISPATCH_TIMEOUT_S = 86400.0
MAX_GRACE_S = float(timeout_stack.KILL_GRACE_MAX_S)
MAX_BLOCKER_WAIT = 500
POLICY_KEYS = ("verify_timeout_s", "stagnation_threshold", "max_dispatches")


class Validated(dict):
    """A config this module validated, frozen in depth.

    Every mapping is read-only and every list a tuple, so a caller that changes
    it by accident gets an error instead of a config that means two things (Q4).
    """

    __slots__ = ()

    def _read_only(self, *args, **kwargs):
        raise TypeError("a validated config is read-only")

    __setitem__ = _read_only
    __delitem__ = _read_only
    __ior__ = _read_only
    update = _read_only
    pop = _read_only
    popitem = _read_only
    clear = _read_only
    setdefault = _read_only

    def __reduce__(self):
        # r36: a config is not pickled. Before this kind it was the proxy that
        # refused; now the same refusal is said in words, at both ends.
        raise TypeError("a validated config is read-only")


def _frozen(value):
    """Deep-freeze a config: read-only mappings and tuples all the way down.

    r36: a nested mapping is the SAME read-only kind as the top level
    (`Validated`, a dict subclass), not a `types.MappingProxyType` -- every reader
    that asks `isinstance(block, dict)` before reading a block (the tracker's
    names, its statuses, the holds, the checks, the limits) saw a proxy as "not a
    mapping" and silently read nothing. Writes are refused at every depth by the
    same overrides the top level has.
    """
    if isinstance(value, dict):
        return Validated({key: _frozen(item)
                          for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(item) for item in value)
    return value


def _shape(call, detail):
    """The one shape refusal: a documented code and the field's path."""
    raise ifc.InterfaceRefused(INTERFACE, call, ifc.SCHEMA_REFUSED, detail)


def _printable(text, limit=24):
    """A text a refusal may quote: no control characters, no lone surrogates."""
    if not isinstance(text, str):
        return None
    if CONTROL.search(text) or any(0xD800 <= ord(char) <= 0xDFFF
                                   for char in text):
        return None
    return text if len(text) <= limit else text[:limit] + "..."


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        _shape(where, "must be a non-empty string")
    if CONTROL.search(value) or any(0xD800 <= ord(char) <= 0xDFFF
                                    for char in value):
        # a newline at the end of an id is a second id (review 2, point 5)
        _shape(where, "carries a control character")
    return value


def _full(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _name(value, where):
    _text(value, where)
    if not _full(NAME_PATTERN, value):
        _shape(where, "is not a name: lower case letters, digits, and '.', '-' "
                      "or '_' between them")
    return value


def _object(value, where):
    if not isinstance(value, dict):
        _shape(where, "must be an object")
    return value


def _keys(value, allowed, where):
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        # Q5: a path made of known key names, and never the unknown key's text
        _shape(where, "unknown key at %s (known: %s)"
               % (where, sorted(allowed)))
    return value


def _text_list(value, where, allow_empty=False):
    if not isinstance(value, list):
        _shape(where, "must be a list")
    if not value and not allow_empty:
        _shape(where, "must name at least one entry")
    for entry in value:
        _text(entry, where)
    return value


def _number(value, where, *, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _shape(where, "must be a number")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        _shape(where, "is not a number a store can hold")
    if not math.isfinite(number):
        _shape(where, "is not finite: a limit that is not a number is no limit")
    if low is not None and number < low:
        _shape(where, "is below %r" % (low,))
    if high is not None and number > high:
        _shape(where, "is above %r" % (high,))
    return number


def _whole(value, where, *, low=1, high=None):
    if isinstance(value, bool) or not isinstance(value, int):
        _shape(where, "must be a whole number")
    if value < low:
        _shape(where, "is below %r" % (low,))
    if high is not None and value > high:
        _shape(where, "is above %r" % (high,))
    return value


def _section(config, name, required=True):
    if name not in config:
        if required:
            _shape(name, "required (CFG-1)")
        return None
    return _object(config[name], name)


# -- secrets, before anything else looks at the config (R10) -----------------
def _texts(value, path, out):
    """Every text in the document with its path, in document order."""
    if isinstance(value, dict):
        for key in value:
            _texts(value[key], "%s.%s" % (path, key) if path else str(key), out)
    elif isinstance(value, list):
        for position, item in enumerate(value):
            _texts(item, "%s[%d]" % (path, position), out)
    elif isinstance(value, str):
        out.append((path, value))
    return out


def _text_sweep(config):
    """Every text in the document: no control character, no lone surrogate.

    R5's one property, checked once for the whole file, so a newline at the end of
    an id, a status or a ref cannot make one thing look like two.
    """
    for path, text in _texts(config, "", []):
        where = path or "config"
        if CONTROL.search(text):
            _shape(where, "carries a control character")
        if ZERO_WIDTH.search(text):
            _shape(where, "carries a zero-width character")
        if any(0xD800 <= ord(char) <= 0xDFFF for char in text):
            _shape(where, "carries a lone surrogate")
        if text != text.strip():
            _shape(where, "carries a leading or trailing space")
    return config


def _user_info(text):
    """A URL with user info: `://` then something with a ':' before any '/'.

    An "@" in a path is not user info (review 3's honest case).
    """
    for match in re.finditer(r"://", text):
        rest = text[match.end():]
        cut = rest.find("/")
        authority = rest if cut < 0 else rest[:cut]
        if "@" in authority and ":" in authority.split("@")[0]:
            return True
    return False


def _words(name):
    """A flag name's words: split at - and _ and where the case changes (G3)."""
    out, word = [], ""
    for char in name:
        if char in "-_":
            if word:
                out.append(word)
            word = ""
            continue
        if word and char.isupper() and (word[-1].islower() or word[-1].isdigit()):
            out.append(word)
            word = ""
        word += char
    if word:
        out.append(word)
    return [one.lower() for one in out]


def _credential_shaped(text):
    """A flag, a NAME=value, an Authorization header or a curl -u, by its name."""
    for match in SECRET_FLAG.finditer(text):
        name, value = match.group(1), match.group(2)
        words = _words(name)
        if any(word in SECRET_WORDS for word in words) and                 not name.lower().endswith("-file") and value.strip():
            return True
    for match in SECRET_ENV.finditer(text):
        name, value = match.group(1), match.group(2)
        if any(word in SECRET_WORDS for word in _words(name)) and value.strip():
            return True
    if re.search(r"(?i)(?:^|[^A-Za-z])authorization\s*:", text):
        return True
    if re.search(r"(?i)(?:^|[^A-Za-z])bearer\s+\S+", text):
        return True
    if re.search(r"(?:^|\s)-u\s+[^:\s]+:\S+", text):
        return True
    for match in SECRET_URL.finditer(text):
        if match.group(1).lower() in SECRET_QUERY and match.group(2).strip():
            return True
    return False


def secrets_check(config):
    """Refuse a credential anywhere in the config; the value is never repeated.

    Q5: values and keys alike, by a path of known key names and indexes only.
    """
    for path, text in _texts(config, "", []):
        where = path or "config"
        if _user_info(text):
            _shape(where, "carries credentials in a URL")
        if _credential_shaped(text):
            _shape(where, "carries a credential-shaped argument")
        if scan_engine.scan_text(text).findings:
            _shape(where, "matches a secret pattern")
    for path in _key_paths(config, "", []):
        where = path or "config"
        if scan_engine.scan_text(path).findings or _credential_shaped(path):
            _shape("config", "a key at a path that carries a secret-shaped name")
    return config


def _key_paths(value, path, out):
    """Every key of the document, as its path (Q5: keys are checked too)."""
    if isinstance(value, dict):
        for key in value:
            child = "%s.%s" % (path, key) if path else str(key)
            if not isinstance(key, str) or CONTROL.search(key) or ZERO_WIDTH.search(key):
                _shape(path or "config", "a key is not a name")
            out.append(child)
            _key_paths(value[key], child, out)
    elif isinstance(value, list):
        for position, item in enumerate(value):
            _key_paths(item, "%s[%d]" % (path, position), out)
    return out


# -- sections ---------------------------------------------------------------
def _statuses(config):
    """R1: the project's own words for workable, done and held."""
    tracker = _object(config.get("tracker"), "tracker")
    statuses = _object(tracker.get("statuses"), "tracker.statuses")
    _keys(statuses, STATUS_KEYS, "tracker.statuses")
    lists = {}
    for name in STATUS_KEYS:
        if name not in statuses:
            _shape("tracker.statuses." + name, "required (CFG-1, R1)")
        # the emptiness rule is the one below, for all three: one guard, one test
        values = _text_list(statuses[name], "tracker.statuses." + name,
                            allow_empty=True)
        for text in values:
            if text != text.strip():
                # a status is compared exactly: a trailing space is another status
                _shape("tracker.statuses." + name,
                       "a status carries a leading or trailing space")
        lists[name] = list(values)
    for name in ("workable", "done"):
        if not lists[name]:
            # an empty workable list makes every ticket unworkable and an empty
            # done list makes no blocker ever complete
            _shape("tracker.statuses." + name, "must not be empty")
    seen = {}
    for name in STATUS_KEYS:
        for text in lists[name]:
            if text in seen:
                _shape("tracker.statuses." + name,
                       "names a status that is already in %r" % (seen[text],))
            seen[text] = name
    statuses.update(lists)
    return statuses


def _tracker(config):
    """The tracker block; its owner, when named, is a platform account name."""
    tracker = _section(config, "tracker")
    _keys(tracker, TRACKER_KEYS, "tracker")
    owner = tracker.get("owner")
    if owner is not None:
        _text(owner, "tracker.owner")
        if not _full(AUTHOR_PATTERN, owner):
            _shape("tracker.owner", "is not a platform account name")
    if "kind" not in tracker:
        _shape("tracker.kind", "required: exactly one tracker.kind (CFG-1)")
    if isinstance(tracker["kind"], (list, tuple)):
        _shape("tracker.kind", "exactly one provider")
    _text(tracker["kind"], "tracker.kind")
    if not _full(NAME_PATTERN, tracker["kind"]) or \
            tracker["kind"] not in TRACKER_KINDS:
        _shape("tracker.kind", "is not a provider the adapters have: %s"
               % (list(TRACKER_KINDS),))
    if "url" in tracker:
        _url(tracker["url"], "tracker.url")
    if "project" in tracker:
        _text(tracker["project"], "tracker.project")
    statuses = _statuses(config)
    if "blocks_link" in tracker:
        link = _text(tracker["blocks_link"], "tracker.blocks_link")
        if link not in ADAPTER_LINKS:
            _shape("tracker.blocks_link", "is not a known link: %s"
                   % (list(ADAPTER_LINKS),))
        tracker["blocks_link"] = link
    else:
        tracker["blocks_link"] = "is blocked by"
    wait = tracker.get("blocker_wait", 50)
    tracker["blocker_wait"] = _whole(wait, "tracker.blocker_wait", low=1,
                                     high=MAX_BLOCKER_WAIT)
    tracker["statuses"] = statuses
    if "states" in tracker:
        tracker["states"] = _states(tracker["states"], statuses)
    return tracker


def _states(value, statuses):
    """`tracker.states`: {harness state: the platform's word} (r24 10).

    Optional. A harness state without an entry stands for itself; one word for
    two harness states is refused (the ticket's own word could not say which it
    is), and the word `DONE` stands on must be one of the project's done
    statuses -- a Done the board does not call done is not a Done.
    """
    if not isinstance(value, dict) or not value:
        _shape("tracker.states", "is an object of harness state -> platform word")
    import state_schema
    out, by_word = {}, {}
    for state, word in value.items():
        if state not in state_schema.TICKET_STATES:
            _shape("tracker.states", "%r is not a harness state %s"
                   % (state, list(state_schema.TICKET_STATES)))
        _text(word, "tracker.states[%r]" % (state,))
        if word.strip().casefold() in by_word:
            _shape("tracker.states", "%r and %r both stand on %r"
                   % (by_word[word.strip().casefold()], state, word))
        by_word[word.strip().casefold()] = state
        out[str(state)] = word.strip()
    done_word = out.get("DONE", "DONE")
    done = {str(one).strip().casefold()
            for one in (statuses or {}).get("done") or ()}
    if done and done_word.casefold() not in done:
        _shape("tracker.states",
               "DONE stands on %r, which is not one of the project's done "
               "statuses %s" % (done_word, sorted((statuses or {}).get("done")
                                                  or ())))
    return out


def _url(value, where):
    _text(value, where)
    if "@" in value:
        _shape(where, "carries credentials (user@host): refused, and not "
                      "repeated here")
    if not _full(URL_PATTERN, value):
        _shape(where, "must be an http(s) URL with a host and no credentials")
    return value


def _code(config):
    code = _section(config, "code")
    _keys(code, CODE_KEYS, "code")
    if "host" not in code:
        _shape("code.host", "required (CFG-1)")
    _name(code["host"], "code.host")
    if "repo" in code:
        _text(code["repo"], "code.repo")
        if not _full(REPO_PATTERN, code["repo"]):
            _shape("code.repo", "is not owner/name")
    if "default_branch" in code:
        _text(code["default_branch"], "code.default_branch")
        if any(char.isspace() for char in code["default_branch"]):
            # git allows no such ref name (G5)
            _shape("code.default_branch", "a branch name carries no space")
    if "owner" in code:
        # the account the project names as the only one that may merge: a host
        # reads its rules against it, and nothing here guesses one
        _text(code["owner"], "code.owner")
        if not _full(AUTHOR_PATTERN, code["owner"]):
            _shape("code.owner", "is not a platform account name")
    return code


def tracker_owner(config):
    """AUT-2: the account whose comment is the owner's on the tracker, or "".

    A validated config's mappings are read-only views, not dicts.
    """
    from collections.abc import Mapping
    tracker = config.get("tracker") if isinstance(config, Mapping) else None
    owner = tracker.get("owner") if isinstance(tracker, Mapping) else None
    return owner.strip() if isinstance(owner, str) else ""


def _selection(config):
    selection = _section(config, "selection")
    _keys(selection, SELECTION_KEYS, "selection")
    named = [name for name in SELECTION_KEYS
             if selection.get(name) not in (None, "", [])]
    if len(named) != 1:
        _shape("selection", "names exactly one of %s, got %s"
               % (list(SELECTION_KEYS), named or "none"))
    kind = config.get("tracker", {}).get("kind")
    if named[0] == "keys":
        keys = _text_list(selection["keys"], "selection.keys")
        if len(set(keys)) != len(keys):
            _shape("selection.keys", "names a key twice")
        for key in keys:
            if not key_ok(kind, key):
                _shape("selection.keys", "is not a key of a %r tracker"
                       % (kind,))
            # a prefixed kind names its project in the key: a key of another
            # project is another project's work, refused here and not later
            if kind in PREFIXED_KINDS:
                project = (config.get("tracker") or {}).get("project")
                if isinstance(project, str) and project.strip()                         and not key.startswith(project.strip() + "-"):
                    _shape("selection.keys",
                           "%r is not a key of project %r on a %r tracker"
                           % (key, project.strip(), kind))
    else:
        _text(selection[named[0]], "selection." + named[0])
    return selection


def _plan_home(config):
    home = _section(config, "plan_home")
    _keys(home, PLAN_HOME_KEYS, "plan_home")
    if "kind" not in home:
        _shape("plan_home.kind", "required (PLN-1)")
    if home["kind"] not in PLAN_HOME_KINDS:
        _shape("plan_home.kind", "is not a plan home; the ticket is the only "
                                 "one: %s" % (list(PLAN_HOME_KINDS),))
    authors = home.get("allowed_authors")
    if authors is None:
        authors = []
    else:
        _text_list(authors, "plan_home.allowed_authors", allow_empty=True)
        for author in authors:
            if not _full(AUTHOR_PATTERN, author):
                _shape("plan_home.allowed_authors", "is not an author name")
    home["allowed_authors"] = list(authors)
    return home


def _floors(values, where):
    floors = {}
    floor = FLOORS["verify_timeout_s"]
    floors["verify_timeout_s"] = _number(
        values.get("verify_timeout_s", floor), where + ".verify_timeout_s",
        low=floor, high=MAX_TIMEOUT_S)
    floors["stagnation_threshold"] = _whole(
        values.get("stagnation_threshold", FLOORS["stagnation_threshold"]),
        where + ".stagnation_threshold", low=1,
        high=FLOORS["stagnation_threshold"])
    floors["max_dispatches"] = _whole(
        values.get("max_dispatches", FLOORS["max_dispatches"]),
        where + ".max_dispatches", low=1, high=FLOORS["max_dispatches"])
    return floors


def _verification(config):
    verification = _section(config, "verification")
    _keys(verification, VERIFICATION_KEYS, "verification")
    commands = verification.get("trusted_commands")
    if commands is None:
        _shape("verification.trusted_commands",
               "required: the commands a verify may run, as argv")
    if not isinstance(commands, list) or not commands:
        _shape("verification.trusted_commands", "must be a non-empty list of argv")
    for argv in commands:
        # R9: one or more texts, the first not blank; an item may hold a space
        # (a path with one), and a single program is a complete argv.
        if not isinstance(argv, list) or not argv:
            _shape("verification.trusted_commands",
                   "each entry is a non-empty argv list")
        for part in argv:
            if not isinstance(part, str):
                _shape("verification.trusted_commands",
                       "argv items are strings")
            if CONTROL.search(part):
                _shape("verification.trusted_commands",
                       "an argv item carries a control character")
        if not argv[0].strip():
            _shape("verification.trusted_commands", "the first item is blank")
        if _credential_shaped(" ".join(argv)):
            # `--password value` as two items is the usual argv form of a flag
            _shape("verification.trusted_commands",
                   "carries a credential-shaped argument")
    verification.update(_floors(verification, "verification"))
    if "lanes" in verification:
        lanes = _text_list(verification["lanes"], "verification.lanes")
        unknown = sorted(set(lanes) - set(decisions.LANES))
        if unknown:
            _shape("verification.lanes", "is not a lane of the plan (%s)"
                   % (list(decisions.LANES),))
    sized = [name for name in ("dispatch_timeout_s", "grace_s")
             if name in verification]
    if sized and len(sized) != 2:
        _shape("verification", "dispatch_timeout_s and grace_s go together")
    if sized:
        timeout_s = _number(verification["dispatch_timeout_s"],
                            "verification.dispatch_timeout_s", low=0.001,
                            high=MAX_DISPATCH_TIMEOUT_S)
        grace_s = _number(verification["grace_s"], "verification.grace_s",
                          low=0.001, high=MAX_GRACE_S)
        violations = timeout_stack.validate_stack(
            timeout_stack.stack_layers(timeout_s, grace_s))
        if violations:
            _shape("verification.grace_s", "the timeout stack does not nest")
        verification["dispatch_timeout_s"] = timeout_s
        verification["grace_s"] = grace_s
    return verification


def _publish(config):
    publish = _section(config, "publish", required=False)
    if publish is None:
        return {"auto_publish_generated": False, "credential_profile": None}
    _keys(publish, PUBLISH_KEYS, "publish")
    auto = publish.get("auto_publish_generated", False)
    if not isinstance(auto, bool):
        _shape("publish.auto_publish_generated", "must be a boolean")
    profile = publish.get("credential_profile")
    if auto:
        if profile is None:
            _shape("publish.credential_profile",
                   "required when auto_publish_generated is true: the profile "
                   "that holds the issue-edit scope")
        _name(profile, "publish.credential_profile")
    elif profile is not None:
        _name(profile, "publish.credential_profile")
    publish["auto_publish_generated"] = auto
    publish.setdefault("credential_profile", None)
    return publish


def _ref_ok(ref):
    """A full refs/heads name by git's own rules, at most one trailing star."""
    if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
        return False
    name = ref[len("refs/heads/"):]
    star = name.endswith("*")
    if star:
        name = name[:-1]
    if not name or "*" in name or ".." in name or "@{" in name \
            or name.startswith("/") or name.endswith(".lock"):
        return False
    if name.endswith("/") and not star:
        return False
    for char in name:
        if char in " ~^:?[\\" or CONTROL.search(char):
            return False
    return True


def _settings(config):
    settings = _section(config, "settings")
    _keys(settings, SETTINGS_KEYS, "settings")
    if "release_refs" not in settings:
        _shape("settings.release_refs",
               "required: the release refs the preflight reads (an empty list "
               "states that the project has none)")
    refs = settings["release_refs"]
    if not isinstance(refs, list):
        _shape("settings.release_refs", "must be a list of ref names")
    for ref in refs:
        if not _ref_ok(ref):
            _shape("settings.release_refs",
                   "is not refs/heads/<name> with at most one trailing star")
    if len(set(refs)) != len(refs):
        _shape("settings.release_refs", "names a ref twice")
    settings["release_refs"] = list(refs)
    # CFG-2 / S3-O67: the settings the owner states as not wanted. A mandatory
    # setting named here is REFUSED at the reading by name; it is never taken out
    # of the check. The names are the preflight's own vocabulary, one source.
    declared = settings.get("not_wanted", [])
    if not isinstance(declared, list):
        _shape("settings.not_wanted", "must be a list of setting names")
    for name in declared:
        _text(name, "settings.not_wanted")
    if len(set(declared)) != len(declared):
        _shape("settings.not_wanted", "names a setting twice")
    if declared:
        import settings_preflight
        known = settings_preflight.known_settings()
        for name in declared:
            if name in known or name.startswith(settings_preflight.OWNER_ONLY):
                continue
            shown = _printable(name) or "a name that cannot be shown"
            _shape("settings.not_wanted",
                   "%r is not a setting the preflight reads" % (shown,))
    settings["not_wanted"] = list(declared)
    return settings


def _policy(config, verification, stated_verification=None):
    policy = _section(config, "policy")
    _keys(policy, POLICY_KEYS, "policy")
    stated = (config.get("verification") or {}) \
        if stated_verification is None else stated_verification
    floors = _floors(policy, "policy")
    for name in POLICY_KEYS:
        if name not in policy:
            continue
        value = floors[name]
        if name in stated and stated[name] != value:
            _shape("policy." + name,
                   "states one setting twice with two values; one setting, one "
                   "value")
        verification[name] = value
    return policy


POLICY_KEY_NAMES = ("scan", "fail_closed", "allow", "allow_markers",
                    "pattern_sets", "publish", "surfaces", "targets")


def _rule_of(detail, limit=64):
    """The rule names of a refusal, never a value (G4/Q5).

    "policy_refused: scanner_unwired: unwired_scan: scan 'x' is not wired" keeps
    its three codes and drops the quotation.
    """
    kept = []
    for part in str(detail or "").split(":"):
        token = part.strip()
        if token.startswith(("[", "'", '"')) or " " in token or "/" in token:
            break
        if not token:
            break
        kept.append(token)
        if len(": ".join(kept)) > limit:
            break
    words = set(re.sub(r"[^a-z_]+", " ", str(detail or "").lower()).split())
    named = sorted(words.intersection(POLICY_KEY_NAMES))
    text = ": ".join(kept + named[-1:]) if named else ": ".join(kept)
    return text or "a policy rule"


def _path_classes(config):
    """COU-1: a project may append tier rows; the one rule is `tier.path_classes`.

    The bar judges a diff at merge against the same table the planner admitted
    it on, so the extension lives here and nowhere else: `extend` rows only, and
    a `replace`, an unknown field or a bad pattern is refused by `tier`'s own
    rule — never a second copy of it. Absent is no extension at all.
    """
    value = config.get("path_classes")
    if value is None:
        return None
    if not isinstance(value, dict):
        _shape("path_classes", "must be an object with 'extend' rows")
    try:
        import tier as tier_module
        tier_module.path_classes(copy.deepcopy(value))
    except Exception as exc:                       # noqa: BLE001 - tier's refusal
        code = getattr(exc, "code", None)
        if code is None:
            raise
        _shape("path_classes", "%s: the table may be extended, never replaced "
                               "or lowered" % (code,))
    return copy.deepcopy(value)


def validate(config):
    """Validate one project config; return a frozen `Validated`.

    Always checks, also what looks validated: a `Validated` handed back in is
    validated again (Q4).
    """
    if isinstance(config, Validated):
        config = {key: _thaw(item) for key, item in config.items()}
    config = copy.deepcopy(_object(config, "config"))
    # R5 and R10: the whole file is swept for control characters and for
    # credentials before any section looks at its own part
    _text_sweep(config)
    secrets_check(config)
    _keys(config, TOP_KEYS, "config")
    if config.get("schema") != SCHEMA:
        _shape("schema", "must be %r" % (SCHEMA,))
    if "project_id" not in config:
        _shape("project_id", "required (CFG-1)")
    project_id = _name(config["project_id"], "project_id")

    tracker = _tracker(config)
    code = _code(config)
    selection = _selection(config)
    plan_home = _plan_home(config)
    stated_verification = copy.deepcopy(config.get("verification") or {})
    verification = _verification(config)
    publish = _publish(config)
    settings = _settings(config)
    policy = _policy(config, verification, stated_verification)
    path_classes = _path_classes(config)

    if "owner_shell" in config and config["owner_shell"] not in OWNER_SHELLS:
        _shape("owner_shell", "must be one of %s" % (sorted(OWNER_SHELLS),))
    for name in ("agent_tools", "owner_only_steps"):
        if name in config:
            _text_list(config[name], name, allow_empty=True)

    if "data_policy" not in config:
        _shape("data_policy", "required (CFG-1, STO-7)")
    try:
        data_policy = ifc.validate_data_policy(
            copy.deepcopy(config["data_policy"]))
    except ifc.InterfaceRefused as exc:
        # G4: the path and the rule, never the value the engine quoted
        raise ifc.InterfaceRefused(
            INTERFACE, "data_policy", ifc.POLICY_REFUSED,
            "refused by the scan engine: %s" % _rule_of(exc.detail)) from None
    if publish["auto_publish_generated"] and \
            "plan" not in data_policy["publish"]["surfaces"]:
        _shape("publish.auto_publish_generated",
               "the data_policy opens no 'plan' surface, so nothing could be "
               "published")

    normalised = copy.deepcopy(config)
    normalised.update({"schema": SCHEMA, "project_id": project_id,
                       "tracker": tracker, "code": code, "selection": selection,
                       "plan_home": plan_home, "verification": verification,
                       "publish": publish, "settings": settings,
                       "policy": policy, "data_policy": data_policy,
                       "path_classes": path_classes})
    return Validated(_frozen(normalised))


def _thaw(value):
    """A frozen config back to plain values, so validate can read it again."""
    if isinstance(value, types.MappingProxyType):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, dict):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def load(path, is_windows=None):
    """Read one config file through `gate_base`, then validate it."""
    try:
        document = gate_base.read_json_file(path, name="config",
                                           is_windows=is_windows)
    except RecursionError:
        _shape("config", "the file nests too deeply to read")
    return validate(document)


# -- the one place readers look for a config's meaning ----------------------
def key_ok(kind, key):
    """Is `key` a key of a tracker of this kind? One table (R5)."""
    pattern = KEY_PATTERNS.get(kind)
    if pattern is None or not isinstance(key, str):
        return False
    return re.fullmatch(pattern, key) is not None


def statuses(config):
    """R1: (workable, done, held), exactly as the project wrote them."""
    tracker = config["tracker"]["statuses"]
    return (tuple(tracker["workable"]), tuple(tracker["done"]),
            tuple(tracker["held"]))


def adapter_link(config):
    """R2: which tracker link, in which direction, the adapter reads.

    The one public function an adapter calls. `TicketView.dependencies` is always
    "must be complete first"; an adapter reading an outward link reverses it
    before it fills the view.
    """
    return dict(ADAPTER_LINKS[config["tracker"]["blocks_link"]])


def selection_of(config):
    """The selection as scan reads it: ('keys', [...]) or ('epic', 'text')."""
    selection = config["selection"]
    for name in SELECTION_KEYS:
        value = selection.get(name)
        if value not in (None, "", []):
            return name, list(value) if name == "keys" else value
    return None, None


def kind_of(config):
    return config["tracker"]["kind"]


def blocker_wait(config):
    return config["tracker"]["blocker_wait"]


def blocks_link(config):
    """The link name the project uses (the adapter's copy is `adapter_link`)."""
    return config["tracker"]["blocks_link"]


def publish_surfaces(config):
    return frozenset(config["data_policy"].get("publish", {}).get("surfaces", ()))


def may_publish(config, surface):
    return surface in publish_surfaces(config)


def plan_authors(config):
    """PLN-1: who may author the plan. Absent or empty is nobody."""
    return tuple(config["plan_home"].get("allowed_authors") or ())


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Validate one project config (CFG-1).")
    parser.add_argument("--config", required=True, metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        config = load(args.config)
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": str(exc),
                          "counts": exc.counts}, indent=2))
        return 2
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "field": exc.call, "detail": exc.detail}, indent=2))
        return 2
    report = _thaw(config)
    report["ok"] = True
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
