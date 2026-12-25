"""The required-job inventory: every CI job the bar owes a run for (MRG-1, MRG-2).

The list of required jobs is **not** a new form: it is the workflows the repo's
own A/B manifest names (`core/ab_git.py:45`, `docs/ab/manifest.json`), read at
the base commit the PR would merge into — so a PR cannot drop a job from the
list that must pass it. On top of that the repository states, in
`.bvh/prepush.json`, which of those jobs a push runs before it goes, their cost,
their command, and the Python the project appoints (MRG-2 R24: a pre-push run
under another interpreter is an environment failure, not a code finding). An
entry naming a job the manifest does not carry is refused, so the second file
can add facts about a job and never a job.

An absent manifest is not an empty list. A missing inventory means the bar
cannot say what "green" is, and it refuses (`inventory_missing`); an empty one
refuses too (`inventory_empty`). Every malformed entry is named and the others
are still read, so one bad item never hides the rest.
"""
import json
import os
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
_CORE = os.path.join(_REPO, "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import ab_git  # noqa: E402
import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Inventory"
SCHEMA = "bvh.prepush/1"
PATH = ab_git.MANIFEST_PATH
PREPUSH_PATH = ".bvh/prepush.json"
MANIFEST_SCHEMA = "bvh.ab.manifest/1"
JOBS_KEY = "workflows"
KNOWN = ("schema", "python", "jobs")
JOB_KEYS = ("name", "cost_s", "prepush", "command")
#: What the plan fixes for the harness repo's own pushes (MRG-2 R24).
HARNESS_PYTHON = "3.10"


class InventoryRefused(RuntimeError):
    """The inventory itself cannot be read: the bar has nothing to hold green."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail or ""
        super().__init__("%s refused (%s): %s" % (call, code, self.detail))


class Job(NamedTuple):
    """One required job: its host name, its cost, and whether a push runs it."""

    name: str
    cost_s: int = 0
    prepush: bool = False
    command: tuple = ()

    def as_dict(self):
        out = {"name": self.name, "cost_s": self.cost_s, "prepush": self.prepush}
        if self.command:
            out["command"] = list(self.command)
        return out


class Inventory(NamedTuple):
    """What the base branch requires, with every entry that did not parse."""

    jobs: tuple
    python: str
    source: str = ""
    problems: tuple = ()

    def names(self):
        return tuple(job.name for job in self.jobs)

    def cheap(self):
        """The jobs a push runs, cheapest first, ties in the file's own order."""
        runs = [job for job in self.jobs if job.prepush]
        return tuple(sorted(runs, key=lambda job: job.cost_s))

    def job(self, name):
        for one in self.jobs:
            if one.name == name:
                return one
        return None

    def as_dict(self):
        return {"python": self.python, "source": self.source,
                "jobs": [job.as_dict() for job in self.jobs],
                "problems": [one.as_dict() for one in self.problems]}


def _text(value, what):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s is not a non-empty text" % what)
    return value.strip()


def _load(body, source):
    """JSON of one file, or the refusal that says what it is instead."""
    if isinstance(body, (bytes, bytearray)):
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return None, refusal.make("inventory_unreadable", source,
                                      "the file is not UTF-8")
    if not isinstance(body, str):
        return None, refusal.make("inventory_unreadable", source,
                                  "the file is not text")
    try:
        return json.loads(body), None
    except ValueError as exc:
        return None, refusal.make("inventory_unreadable", source,
                                  "the file is not JSON: %s"
                                  % type(exc).__name__)


def names_of(manifest_body, source=PATH):
    """The required job names the A/B manifest states, and its own problems."""
    problems = []
    body, why = _load(manifest_body, source)
    if why is not None:
        return (), (why,)
    if not isinstance(body, dict):
        return (), (refusal.make("inventory_unreadable", source,
                                 "the manifest is %s, not an object"
                                 % type(body).__name__),)
    if body.get("schema") != MANIFEST_SCHEMA:
        problems.append(refusal.make("inventory_unreadable", source,
                                     "schema is %r, not %r"
                                     % (body.get("schema"), MANIFEST_SCHEMA)))
    listed = body.get(JOBS_KEY)
    if not isinstance(listed, list):
        problems.append(refusal.make("inventory_unreadable", source,
                                     "%s is %s, not a list"
                                     % (JOBS_KEY, type(listed).__name__)))
        return (), tuple(problems)
    names, seen = [], set()
    for index, raw in enumerate(listed):
        where = "%s %s[%d]" % (source, JOBS_KEY, index)
        if not isinstance(raw, str) or not raw.strip():
            problems.append(refusal.make("inventory_item", where,
                                         "%r is not a job name" % (raw,)))
            continue
        if raw.strip() in seen:
            problems.append(refusal.make("inventory_item", where,
                                         "a second job named %r" % raw.strip()))
            continue
        seen.add(raw.strip())
        names.append(raw.strip())
    return tuple(names), tuple(problems)


def parse(manifest_body, prepush_body=None, source=PATH,
          prepush_source=PREPUSH_PATH):
    """The inventory: the manifest's jobs, then the pre-push facts about them."""
    names, problems = names_of(manifest_body, source)
    problems = list(problems)
    python, cheap = "", {}
    if prepush_body is not None:
        body, why = _load(prepush_body, prepush_source)
        if why is not None:
            problems.append(why)
            body = {}
        if not isinstance(body, dict):
            problems.append(refusal.make("inventory_unreadable", prepush_source,
                                         "the file is %s, not an object"
                                         % type(body).__name__))
            body = {}
        for key in body:
            if key not in KNOWN:
                problems.append(refusal.make("inventory_unreadable",
                                             prepush_source,
                                             "unknown key %r" % (key,)))
        if body.get("schema") != SCHEMA:
            problems.append(refusal.make("inventory_unreadable", prepush_source,
                                         "schema is %r, not %r"
                                         % (body.get("schema"), SCHEMA)))
        try:
            python = _text(body.get("python"), "python")
        except ValueError as exc:
            problems.append(refusal.make("inventory_unreadable", prepush_source,
                                         str(exc)))
        listed = body.get("jobs", [])
        if not isinstance(listed, list):
            problems.append(refusal.make("inventory_unreadable", prepush_source,
                                         "jobs is %s, not a list"
                                         % type(listed).__name__))
            listed = []
        for index, raw in enumerate(listed):
            where = "%s jobs[%d]" % (prepush_source, index)
            if not isinstance(raw, dict):
                problems.append(refusal.make("inventory_item", where,
                                             "%s is not an object"
                                             % type(raw).__name__))
                continue
            for key in raw:
                if key not in JOB_KEYS:
                    problems.append(refusal.make("inventory_item", where,
                                                 "unknown key %r" % (key,)))
            try:
                name = _text(raw.get("name"), "name")
            except ValueError as exc:
                problems.append(refusal.make("inventory_item", where, str(exc)))
                continue
            if name not in names:
                problems.append(refusal.make(
                    "inventory_item", where,
                    "%r is not a job of %s: the pre-push file adds facts, "
                    "never a job" % (name, source)))
                continue
            cost = raw.get("cost_s", 0)
            if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
                problems.append(refusal.make("inventory_item", where,
                                             "cost_s is %r, not a whole number "
                                             "of seconds" % (cost,)))
                cost = 0
            prepush = raw.get("prepush", False)
            if not isinstance(prepush, bool):
                problems.append(refusal.make("inventory_item", where,
                                             "prepush is %r, not a boolean"
                                             % (prepush,)))
                prepush = False
            command = raw.get("command", [])
            if not isinstance(command, (list, tuple)) or \
                    any(not isinstance(part, str) or not part for part in command):
                problems.append(refusal.make("inventory_item", where,
                                             "command is %r, not a list of texts"
                                             % (command,)))
                command = []
            if prepush and not command:
                problems.append(refusal.make("inventory_item", where,
                                             "a pre-push job states no command"))
            cheap[name] = Job(name, cost, prepush, tuple(command))
    jobs = tuple(cheap.get(name) or Job(name) for name in names)
    return Inventory(jobs, python, source, tuple(problems))


def read(host, base_ref, call="read"):
    """The inventory at a base ref: read from the base, never from the PR tree."""
    if not isinstance(base_ref, str) or not base_ref.strip():
        raise InventoryRefused(call, ifc.ARGUMENT_MISSING,
                               "no base ref: the inventory is read from one")
    try:
        manifest = host.read_blob(base_ref, PATH)
    except ifc.InterfaceRefused as exc:
        if exc.code in (ifc.ADAPTER_UNKNOWN, ifc.KEY_LOOKUP_MISSING,
                        ifc.BRANCH_MISSING):
            raise InventoryRefused(call, ifc.ADAPTER_UNKNOWN,
                                   "no %s at %s: %s"
                                   % (PATH, base_ref, exc.code)) from exc
        raise
    if not manifest:
        raise InventoryRefused(call, ifc.ADAPTER_UNKNOWN,
                               "%s at %s is empty" % (PATH, base_ref))
    try:
        prepush = host.read_blob(base_ref, PREPUSH_PATH)
    except ifc.InterfaceRefused:
        prepush = None
    one = parse(manifest, prepush,
                source="%s@%s" % (PATH, base_ref),
                prepush_source="%s@%s" % (PREPUSH_PATH, base_ref))
    if not one.jobs and not one.problems:
        raise InventoryRefused(call, ifc.ARGUMENT_MISSING,
                               "%s at %s names no job" % (PATH, base_ref))
    return one


def reasons(one, call="read"):
    """Why the inventory cannot hold a head green, its own problems included."""
    if one is None:
        return [refusal.make("inventory_missing", PATH,
                             "no manifest; an absent list is not 'none required'")]
    if not one.jobs and not one.problems:
        return [refusal.make("inventory_empty", one.source or PATH,
                             "the manifest names no job")]
    return list(one.problems)
