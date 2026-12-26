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
import re
import sys
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ab_git  # noqa: E402
import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Inventory"
SCHEMA = "bvh.prepush/1"
PATH = ab_git.MANIFEST_PATH
PREPUSH_PATH = ".bvh/prepush.json"
MANIFEST_SCHEMA = "bvh.ab.manifest/1"
JOBS_KEY = "workflows"
WORKFLOW_KEY = "workflows"
#: A workflow file's own shape: its display name and the ids under `jobs:`.
NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$")
JOBS_LINE = re.compile(r"^jobs:\s*$")
JOB_ID = re.compile(r"^  ([A-Za-z0-9_.-]+):\s*$")
KNOWN = ("schema", "python", "jobs", "workflows", "hooks")
JOB_KEYS = ("job", "name", "cost_s", "command")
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
    """One required job: the id the workflow states, and the workflow it is in."""

    name: str
    workflow: str = ""

    def as_dict(self):
        return {"name": self.name, "workflow": self.workflow}


class Workflow(NamedTuple):
    """One workflow as its own file at the base states it: name, path, job ids."""

    name: str
    path: str
    jobs: tuple = ()


class Step(NamedTuple):
    """One cheap check a push runs first, and the required job it stands for."""

    job: str
    name: str
    cost_s: int = 0
    command: tuple = ()

    def as_dict(self):
        return {"job": self.job, "name": self.name, "cost_s": self.cost_s,
                "command": list(self.command)}


class Inventory(NamedTuple):
    """What the base branch requires, with every entry that did not parse."""

    jobs: tuple
    python: str = ""
    source: str = ""
    problems: tuple = ()
    steps: tuple = ()
    workflows: tuple = ()
    #: CTL-4, when the file asks for it: `{"hook": "pre-push"}`. A push checks
    #: that hook before it runs a step; absent means the file did not ask.
    hooks: dict = None

    def workflow(self, name):
        for one in self.workflows:
            if one.name == name:
                return one
        return None

    def names(self):
        return tuple(job.name for job in self.jobs)

    def cheap(self):
        """The pre-push steps, cheapest first, ties in the file's own order."""
        return tuple(sorted(self.steps, key=lambda one: one.cost_s))

    def step(self, name):
        for one in self.steps:
            if one.name == name:
                return one
        return None

    def job(self, name):
        for one in self.jobs:
            if one.name == name:
                return one
        return None

    def as_dict(self):
        return {"python": self.python, "source": self.source,
                "jobs": [job.as_dict() for job in self.jobs],
                "workflows": [{"name": one.name, "path": one.path,
                               "jobs": list(one.jobs)}
                              for one in self.workflows],
                "steps": [one.as_dict() for one in self.steps],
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


def workflow_jobs(body, path="the workflow"):
    """One workflow file's display name and its job ids, read from the text.

    Only what a workflow file states at the top level is read: `name:` and the
    ids under `jobs:` (a two-space key, which is what a job id is). A file that
    states no name or no job is a problem, named.
    """
    if isinstance(body, (bytes, bytearray)):
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("%s is not UTF-8" % path)
    name, jobs, inside = "", [], False
    for line in str(body).splitlines():
        if not inside:
            hit = NAME_LINE.match(line)
            if hit and not name:
                name = hit.group(1).strip("\"'")
            if JOBS_LINE.match(line):
                inside = True
            continue
        hit = JOB_ID.match(line)
        if hit:
            jobs.append(hit.group(1))
            continue
        if line.strip() and not line.startswith(" "):
            break
    if not name:
        raise ValueError("%s states no name" % path)
    if not jobs:
        raise ValueError("%s states no job" % path)
    return name, tuple(jobs)


def mapping(prepush_body, prepush_source=PREPUSH_PATH):
    """Which workflow file(s) each display name stands for, as the file states it."""
    if prepush_body is None:
        return {}, []
    body, why = _load(prepush_body, prepush_source)
    if why is not None or not isinstance(body, dict):
        return {}, [why] if why is not None else []
    listed = body.get(WORKFLOW_KEY)
    if listed is None:
        return {}, [refusal.make("inventory_unreadable", prepush_source,
                                 "no %r map: a workflow name cannot be read as "
                                 "a job" % WORKFLOW_KEY)]
    if not isinstance(listed, dict):
        return {}, [refusal.make("inventory_unreadable", prepush_source,
                                 "%r is %s, not a map" % (WORKFLOW_KEY,
                                                          type(listed).__name__))]
    out, problems = {}, []
    for name, paths in listed.items():
        if not isinstance(paths, list) or not paths or                 any(not isinstance(one, str) or not one for one in paths):
            problems.append(refusal.make("inventory_unreadable", prepush_source,
                                         "%r names no file" % (name,)))
            continue
        out[str(name)] = list(paths)
    return out, problems


def parse(manifest_body, prepush_body=None, source=PATH,
          prepush_source=PREPUSH_PATH, workflow_bodies=None):
    """The inventory: the manifest's jobs, then the pre-push facts about them."""
    names, problems = names_of(manifest_body, source)
    problems = list(problems)
    python, steps, found = "", [], []
    listed_jobs = []
    files, file_problems = mapping(prepush_body, prepush_source)
    problems.extend(file_problems)
    bodies = dict(workflow_bodies or {})
    for workflow in names:
        paths = files.get(workflow)
        if not paths:
            problems.append(refusal.make(
                "inventory_unreadable", workflow,
                "the manifest names this workflow and no file stands for it; "
                "its jobs cannot be read"))
            continue
        one_jobs, one_ok = [], False
        for path in paths:
            body = bodies.get(path)
            if body is None:
                problems.append(refusal.make("inventory_unreadable",
                                             "%s %s" % (workflow, path),
                                             "the workflow file was not read"))
                continue
            try:
                stated, ids = workflow_jobs(body, path)
            except ValueError as exc:
                problems.append(refusal.make("inventory_unreadable", path,
                                             str(exc)))
                continue
            if stated != workflow:
                problems.append(refusal.make(
                    "inventory_unreadable", path,
                    "the file's name is %r, the manifest's workflow %r"
                    % (stated, workflow)))
                continue
            one_jobs.extend(ids)
            one_ok = True
        if one_ok:
            found.append(Workflow(workflow, paths[0], tuple(one_jobs)))
            for name in one_jobs:
                listed_jobs.append(Job(name, workflow))
    for path in bodies:
        if not any(path in paths for paths in files.values()):
            problems.append(refusal.make(
                "inventory_unreadable", path,
                "a workflow file the manifest does not carry"))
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
        hooks = None
        asked = body.get("hooks")
        if asked is not None:
            if not isinstance(asked, dict):
                problems.append(refusal.make(
                    "inventory_unreadable", prepush_source,
                    "hooks is %s, not an object" % type(asked).__name__))
            else:
                unknown = sorted(set(asked) - {"hook"})
                if unknown:
                    problems.append(refusal.make(
                        "inventory_unreadable", prepush_source,
                        "hooks names unknown key(s) %s" % (unknown,)))
                name = asked.get("hook")
                if not isinstance(name, str) or not name.strip():
                    problems.append(refusal.make(
                        "inventory_unreadable", prepush_source,
                        "hooks names no hook: %r" % (name,)))
                else:
                    hooks = {"hook": name.strip()}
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
                job = _text(raw.get("job"), "job")
                name = _text(raw.get("name"), "name")
            except ValueError as exc:
                problems.append(refusal.make("inventory_item", where, str(exc)))
                continue
            if job not in [one.name for one in found]:
                problems.append(refusal.make(
                    "inventory_item", where,
                    "%r is not a workflow of %s: the pre-push file adds "
                    "facts, never a job" % (job, source)))
                continue
            cost = raw.get("cost_s", 0)
            if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
                problems.append(refusal.make("inventory_item", where,
                                             "cost_s is %r, not a whole number "
                                             "of seconds" % (cost,)))
                cost = 0
            command = raw.get("command", [])
            if not isinstance(command, (list, tuple)) or \
                    any(not isinstance(part, str) or not part for part in command):
                problems.append(refusal.make("inventory_item", where,
                                             "command is %r, not a list of texts"
                                             % (command,)))
                command = []
            if not command:
                problems.append(refusal.make("inventory_item", where,
                                             "a pre-push step states no command"))
            steps.append(Step(job, name, cost, tuple(command)))
    jobs = tuple(listed_jobs)
    return Inventory(jobs, python, source, tuple(problems), tuple(steps),
                     tuple(found), hooks)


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
    bodies, unread = {}, []
    for workflow, paths in (mapping(prepush)[0] or {}).items():
        for path in paths:
            try:
                bodies[path] = host.read_blob(base_ref, path)
            except ifc.InterfaceRefused as exc:
                unread.append((path, exc.code))
    one = parse(manifest, prepush,
                source="%s@%s" % (PATH, base_ref),
                prepush_source="%s@%s" % (PREPUSH_PATH, base_ref),
                workflow_bodies=bodies)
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
