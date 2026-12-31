#!/usr/bin/env python3
"""adapters — the one closed table of adapters, by the name in the config (B14).

The config names one family; this module builds the tracker, the code host and
the session host for it. A name that is not in the table, or no name at all, is
a refusal to start: the governor never guesses an adapter, and it never builds a
bare one silently.

| family | tracker | code host | session host |
|---|---|---|---|
| `fake` | the repository's strict fake | the repository's strict fake | S7a-A's fake host behind the real adapter |
| `kimi-code` | `jira_adapter.JiraTrackerAdapter` over the port's own live calls (S6) | `bar.hosts.GitHubHost` / `BitbucketHost` over an HTTP transport (S5) | the real host adapter (SES-1) over the host's own instance record |

`fake` is the test family, named as one: the governor's tests drive the *shipped*
start-up path with it, so the wiring under test is the wiring that runs.

`kimi-code` is built from the **project's config** (`contracts/project-config.schema.json`,
CFG-1), which the family's block names with `project` (a file path) — the family
reads `tracker.kind`, `tracker.blocks_link`, `tracker.statuses`, `code.host` and
`code.repo` from that one file and nothing else. What this build has no adapter
for is refused **at start, by name**: a `tracker.kind` other than `jira`, a
`code.host` outside the bar's two, a missing credential. The code host's
transport is the one the block names, or the shipped `gov/http_transport.py`.

Credentials are names here, never values: the tracker is Jira Cloud REST v3 over
`gov/http_transport.py`, with its site and account as names and its API token a
**reader** (`tracker_credential`, or a named profile's command), the session host
reads the host's bearer from the token file beside its instance record at use
time, and a code host takes a `credential` reader. The reader for a named profile
is the governor's own machine-local mapping — a profile's name to an **argv list
that
prints the credential** — run at the moment of the call: its one line lives in
memory for that call only, is never stored, logged, put in an environment
variable, an error text or a record, and its stderr is never repeated. A timeout,
an exit code other than 0, empty output or more than one line is a named refusal.
At start every profile the mapping names is resolved once and thrown away, so a
missing one is refused there; no value is read, printed or kept here.

The ticket's statuses are the project's own words: `statuses()` is the one
mapping (workable, done, held) from `tracker.statuses`, the tracker's finished
check is the project's `done` list (never this build's `DONE`), and a status in
no list is unknown — `core/readiness.py` holds such a ticket with the same three
names from the same call (R1), and the hold is named once for that ticket, not
on every tick. The reader of that rule is readiness (`scan` + `judge`); this
module keeps no second copy of it.

The family's block (the value the config's `adapters` carries):

    {"family": "kimi-code", "project": "<path or the config object>",
     "tracker_transport": "<module:attr> or a transport",
     "code_transport":    "<module:attr> or a transport",
     "code_credential":   "<module:attr> or a reader",
     "credential_profile": "<a name>",
     "credential_profiles": {"<a name>": ["<program>", "<argument>", ...]},
     "session_root": "<folder>", "session_token": "<file>",
     "session_transport": "<module:attr> or a transport",
     "code_principal": "<the account the host acts as>"}

A `module:attr` name is resolved from this process's own `sys.path`; a name it
cannot import, or one that is not callable, is a refusal at start. A key the
family does not read is refused by name, not ignored.

Stdlib only, Python 3.10.
"""
import hashlib
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
_TESTS = os.path.join(_PKG, "tests")
_CORE_TESTS = os.path.join(_CORE, "tests")
for _path in (_CORE, _HERE, _PKG, _TESTS, _CORE_TESTS):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "Adapters"
#: The families this build knows; a config names one of them.
TABLE = ("fake", "kimi-code")
#: What the real family still lacks, by step — quoted in the report. Empty: the
#: two steps it named (S-PLN's tracker, S5's code host) are wired below; what
#: remains limited is the tracker *kind*, which `KINDS` states.
MISSING = {"kimi-code": ()}
#: The tracker kinds this build has an adapter for, and the code hosts it has.
KINDS = ("jira",)
HOSTS = ("bitbucket", "github")
#: The three names the project's own status words are read under (R1).
STATUS_GROUPS = ("workable", "done", "held")
#: Every key the `kimi-code` block reads; anything else is refused by name.
OPTIONS = ("family", "project", "project_sha256", "tracker_transport",
           "tracker_site", "tracker_account", "tracker_credential",
           "tracker_credential_profile", "tracker_cloud_id",
           "tracker_owner_account",
           "code_transport",
           "code_credential", "credential_profile", "credential_profiles",
           "session_root", "session_token", "session_transport",
           "code_principal")
#: How long a profile's command may take, and how much of its answer is read.
CREDENTIAL_TIMEOUT_S = 30.0
CREDENTIAL_OUTPUT_LIMIT = 4096
#: How long one answer is kept in this process's memory: a key-vault read costs
#: seconds, and a tick asks several times. Never a file, a log, a record, an
#: environment variable or an error text; a 401 drops it.
CREDENTIAL_TTL_S = 300.0
#: A project config is a small document; past this it is not one.
PROJECT_LIMIT = 4 * 1024 * 1024


class AdapterRefused(RuntimeError):
    """A family this build will not build."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Adapters(NamedTuple):
    """The three adapters of one family; any may be None when it is not built."""

    family: str
    tracker: Optional[object]
    code_host: Optional[object]
    session_host: Optional[object]

    def as_dict(self):
        return {"family": self.family,
                "tracker": None if self.tracker is None else
                type(self.tracker).__name__,
                "code_host": None if self.code_host is None else
                type(self.code_host).__name__,
                "session_host": None if self.session_host is None else
                type(self.session_host).__name__}


def build(family, *, conn=None, leases=None, config=None, wait=None,
          only=None):
    """Build one family; unknown, absent or unbuildable refuses by name.

    `family` is the config's own value: a name, or for `kimi-code` the block
    above (the config is JSON and cannot carry a callable, so the block names its
    transports and its profile and this module resolves each name).

    `only` names the parts a caller needs — `"tracker"`, `"code_host"`,
    `"session_host"` — and the rest are left unbuilt (None): a command that
    reads one side (`ops.py adopt`) builds neither the other adapter nor the
    session host, so an offline recovery does not wait for a desktop host. The
    default is all three, as the tick has always had them.
    """
    want = _parts(only)
    options = {}
    if isinstance(family, dict):
        options = dict(family)
        family = options.pop("family", None)
    if family is None or (isinstance(family, str) and not family.strip()):
        raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                             "the config names no adapter family; known: %s"
                             % (list(TABLE),))
    if not isinstance(family, str) or family not in TABLE:
        raise AdapterRefused("build", ifc.ADAPTER_UNKNOWN,
                             "%r is not an adapter family; known: %s"
                             % (family, list(TABLE)))
    if family == "fake":
        _only(options, (), "fake")
        return _fake(conn=conn, leases=leases, config=config or {}, wait=wait,
                     want=want)
    return _kimi_code(conn=conn, leases=leases, config=config or {},
                      wait=wait, options=options, want=want)


#: The parts a family is made of (`build(only=...)`); all of them by default.
PARTS = ("tracker", "code_host", "session_host")


def _parts(only):
    if only is None:
        return frozenset(PARTS)
    if isinstance(only, str):
        only = (only,)
    unknown = sorted(set(only) - set(PARTS))
    if unknown or not only:
        raise AdapterRefused(
            "build", ifc.REQUEST_INVALID,
            "only names parts of a family: %s (asked for: %s)"
            % (list(PARTS), list(only)))
    return frozenset(only)


def _platform_repo(transport):
    """The repository slug a recorded platform states (its own, never a constant)."""
    state = getattr(transport, "state", None)
    slug = str(getattr(state, "repo", "") or "").strip()
    return slug or "example/repo"


def project_source(config, options=None):
    """The project's file or object, chosen where every adapter chooses it.

    The family's block (`config["adapters"]`) may name `project` beside its
    other options; the configuration's top-level key is the fallback (the one
    `gov/wiring.py` names). One function, so a reader outside the adapters --
    `scripts/pin_g0.py`'s protected base -- cannot read another block than the
    adapters do.
    """
    config = config or {}
    options = dict(options or {})
    family = config.get("adapters")
    if isinstance(family, dict) and family.get("project") is not None:
        return family["project"]
    if options.get("project") is not None:
        return options["project"]
    return config.get("project")


def code_host(config, options=None):
    """The family's code host alone: the G0 pin's reader (AUT-2 R21, R24).

    The governor builds its tracker, code host and session host together; a
    command that reads one commit needs the code host and must not start a
    session host beside it. The family is the config's own (`adapters`), and
    the construction is the one the tick uses for that adapter.
    """
    config = config or {}
    family = config.get("adapters")
    options = dict(options or {})
    if isinstance(family, dict):
        options = dict(family)
        family = options.pop("family", None)
    if family == "fake":
        _only(options, (), "fake")
        import adapter_doubles
        host = adapter_doubles.StrictCodeHost()
        _point_fake_host(host, config.get("repo_checkout"))
        code_path = config.get("fake_code_host")
        if code_path:
            import platform_double
            from bar import hosts as hosts_module
            transport = platform_double.github_in_file(
                os.path.abspath(str(code_path)))
            # M-8: the recorded platform's own repository slug, never a constant
            host = hosts_module.GitHubHost(transport, _platform_repo(transport),
                                           principal=platform_double.APP)
        return host
    if not isinstance(family, str) or family not in TABLE:
        raise AdapterRefused("build", ifc.ADAPTER_UNKNOWN,
                             "%r is not an adapter family; known: %s"
                             % (family, list(TABLE)))
    _only(options, OPTIONS, "kimi-code")
    # the family's block may name the project beside its options; the top-level
    # key is the fallback, read by the one function every adapter uses (`AA-3`)
    options["project"] = project_source(config, options)
    if options.get("project_sha256") is None \
            and config.get("project_sha256") is not None:
        options["project_sha256"] = config["project_sha256"]
    return _code_host(_project(config, options), options)


def _only(options, allowed, family):
    """A key the builder does not read is refused by name, never ignored."""
    unknown = sorted(set(options) - set(allowed))
    if unknown:
        raise AdapterRefused("build", ifc.REQUEST_INVALID,
                             "the %s block carries key(s) %s this build does "
                             "not read" % (family, unknown))


# -- the project's own words (R1) -------------------------------------------
def statuses(project):
    """The one mapping: the harness's three states onto the project's words.

    The same three names, from the same call, are what `core/readiness.py` builds
    its board filter from (TRK-1); nothing here keeps a second table.
    """
    import project_config
    return dict(zip(STATUS_GROUPS, project_config.statuses(project)))


def _fake(*, conn=None, leases=None, config=None, wait=None, want=None):
    """The test family: the shipped wiring over the repository's own doubles.

    The fake host is S7a-A's loopback server; the adapter speaks to it through
    the shipped `HTTPTransport`, so the path under test is the shipped one.

    Two optional keys let a *process* of its own be the test's world (S7b-2's
    finding: a governor that starts its own host cannot be driven from outside
    its process, and a tracker in its memory dies with it):

    * `fake_host`: a folder holding one host instance record and its
      `server.token` (`host_instances`' own shape). The adapter then speaks to
      that already-serving host through the shipped instance reader — the
      session aliveness check is the record's own pid — and starts nothing.
    * `fake_tracker`: a path to the file tracker (`tests/durable_tracker.py`),
      so comments and intent keys survive a governor's exit and a page is looked
      up before it is written twice.
    * `fake_code_host`: a path to the platform double's state
      (`tests/platform_double.py`), behind the bar's own GitHub class. Every
      write is saved before its answer, so a governor killed inside a write
      leaves the object and the restart's lookup settles it; `delay_path` beside
      the file arms the hold a test kills in.

    The code host is otherwise the strict fake in this process.

    `host_ttl_seconds` (optional) is the session lease a start takes; a smoke
    that suspends a governor for longer than its lease sets it short. With the
    three keys absent the family is exactly what it was: a host in this process
    and a tracker in this memory.

    `want` is the parts a caller asked for (`build(only=...)`); a part not asked
    for is None, and none of its resources is started.
    """
    import adapter_doubles
    import fake_host
    import host_instances
    import session_host

    want = frozenset(PARTS) if want is None else want
    adapter = None
    if "session_host" in want:
        external = config.get("fake_host")
        token = "tok-fake-0123456789"
        fake = None
        instance = None
        if external:
            folder = os.path.abspath(str(external))
            instances = host_instances.HostInstances(
                root=folder, token_path=os.path.join(folder, "server.token"))
        else:
            fake = fake_host.FakeHost(
                server_id=config.get("instance_id") or "srv-fake",
                host_version="2.11.0", token=token)
            fake.start()
            instance = host_instances.Instance(
                server_id=fake.server_id if hasattr(fake, "server_id")
                else "srv-fake",
                host="127.0.0.1", port=fake.port, pid=os.getpid(),
                token=token, host_version="2.11.0", started_at=0.0,
                path="<memory>")

            class Fixed:
                def read(self):
                    return instance

                def alive(self, one):
                    return True

            instances = Fixed()

        adapter = session_host.SessionHost(
            instances, transport=session_host.HTTPTransport(), conn=conn,
            slots=getattr(session_host, "SlotGate")(leases) if leases is not None
            else None, pages=config.get("host_pages"),
            rehearsal=bool(config.get("rehearsal")),
            wait=wait or (lambda seconds: None),
            **({"ttl_seconds": float(config["host_ttl_seconds"])}
               if config.get("host_ttl_seconds") is not None else {}))
        adapter.fake = fake
        adapter.instance = instance
    tracker = None
    if "tracker" in want:
        tracker_path = config.get("fake_tracker")
        if tracker_path:
            import durable_tracker
            tracker = durable_tracker.JsonTracker(
                os.path.abspath(str(tracker_path)))
        else:
            tracker = adapter_doubles.StrictTracker()
    host = None
    if "code_host" in want:
        host = adapter_doubles.StrictCodeHost()
        _point_fake_host(host, config.get("repo_checkout"))
        code_path = config.get("fake_code_host")
        if code_path:
            # the platform double's state in one file, behind the bar's own
            # GitHub class: a write is saved before its answer, so a governor
            # killed inside it leaves the object behind and the restart's lookup
            # can settle it
            import platform_double
            bar_dir = os.path.join(_PKG, "bar")
            if bar_dir not in sys.path:
                sys.path.insert(0, bar_dir)
            import hosts as hosts_module
            transport = platform_double.github_in_file(
                os.path.abspath(str(code_path)))
            # M-8: the recorded platform's own repository slug, never a constant
            host = hosts_module.GitHubHost(transport, _platform_repo(transport),
                                           principal=platform_double.APP)
    return Adapters("fake", tracker, host, adapter)


def _point_fake_host(host, clone):
    """The fixture's doubled code host states the base the real checkout holds.

    The fake family is a fixture, and a governor given a real checkout (the key
    it places lanes from) needs a base commit the worktree can be cut at: the
    doubled host's base branch answers that checkout's HEAD, and the seed's runs
    move with it. A checkout that is not a repository leaves the host as it was,
    and the start refuses at the fetch with its own code.
    """
    if not isinstance(clone, str) or not os.path.isdir(clone):
        return host
    import adapter_doubles
    try:
        run = subprocess.run(["git", "-C", os.path.abspath(clone), "rev-parse",
                              "HEAD"], capture_output=True, text=True,
                             timeout=60)
    except (OSError, subprocess.SubprocessError):
        return host
    sha = (run.stdout or "").strip()
    if run.returncode != 0 or len(sha) != 40:
        return host
    base_ref = adapter_doubles.BASE_REF
    refs = getattr(host, "refs", None)
    if not isinstance(refs, dict) or base_ref not in refs:
        return host
    refs[base_ref] = sha
    getattr(host, "shas", set()).add(sha)
    getattr(host, "parents", {}).setdefault(sha, ())
    # the seed's content is the base commit's content, whatever SHA the fixture
    # gave it: the blob and the tree follow the commit to the checkout's own
    seed = adapter_doubles.BASE_SHA
    blobs = getattr(host, "blobs", None)
    if isinstance(blobs, dict):
        for (rev, path), body in list(blobs.items()):
            if rev == seed:
                blobs.setdefault((sha, path), body)
    trees = getattr(host, "trees", None)
    if isinstance(trees, dict) and seed in trees:
        trees.setdefault(sha, trees[seed])
    getattr(host, "trees", {}).setdefault(sha, "tree-" + sha[:12])
    # a fixture may seed its blobs after the governor is built, so the base
    # commit's content is also read through the checkout's SHA by falling back
    # to the seed: the checkout is that base snapshot
    blob_read = getattr(host, "read_blob", None)
    tree_read = getattr(host, "tree_of", None)
    refs_now = getattr(host, "refs", {})

    def read_blob(rev, path, _inner=blob_read, _refs=refs_now, _sha=sha,
                  _seed=seed):
        try:
            return _inner(rev, path)
        except ifc.InterfaceRefused:
            if _sha in (rev, _refs.get(rev)):
                return _inner(_seed, path)
            raise

    def tree_of(rev, _inner=tree_read, _refs=refs_now, _sha=sha, _seed=seed):
        try:
            return _inner(rev)
        except ifc.InterfaceRefused:
            if _sha in (rev, _refs.get(rev)):
                return _inner(_seed)
            raise
    if callable(blob_read):
        host.read_blob = read_blob
    if callable(tree_read):
        host.tree_of = tree_of
    for name, one in list((getattr(host, "runs", {}) or {}).items()):
        if getattr(one, "sha", None) == adapter_doubles.BASE_SHA:
            replace = getattr(one, "_replace", None)
            if callable(replace):
                host.runs[name] = replace(sha=sha)
            else:
                import dataclasses
                host.runs[name] = dataclasses.replace(one, sha=sha)
    return host


def _kimi_code(*, conn=None, leases=None, config=None, wait=None, options=None,
               want=None):
    """The production shape, from the project's config: three real adapters.

    One construction per adapter, built once at the governor's start and reused
    (the tick gates the tracker and the code host itself, `gov/tick.py`); nothing
    here is rebuilt per call, and the session host's page writer is the governor's
    own `host_pages`, as the `fake` family's is.

    `want` is the parts a caller asked for (`build(only=...)`): a part not asked
    for is not constructed at all, and its names and credentials are not read.
    """
    options = dict(options or {})
    _only(options, OPTIONS, "kimi-code")
    want = frozenset(PARTS) if want is None else want
    # the governor's configuration names the project once (`project`, the key
    # `gov/wiring.py` reads); the family block may name it too, and the block is
    # read where the other adapters read it (`project_source`, AA-3)
    options["project"] = project_source(config, options)
    if options.get("project_sha256") is None             and config.get("project_sha256") is not None:
        options["project_sha256"] = config["project_sha256"]
    project = _project(config or {}, options)
    # the machine's mapping is checked at start: a profile the parts this call
    # builds do not use is not resolved, so an offline recovery of one side
    # does not fail because the other side's command is down (AB-3)
    profiles = _profiles(options.get("credential_profiles"))
    if profiles:
        needed = set()
        if "tracker" in want:
            name = options.get("tracker_credential_profile")
            if isinstance(name, str) and name:
                needed.add(name)
        if "code_host" in want:
            name = options.get("credential_profile")
            if isinstance(name, str) and name:
                needed.add(name)
        chosen = {name: profiles[name] for name in sorted(needed)
                  if name in profiles}
        if chosen:
            try:
                _resolve_once(chosen)
            except ifc.InterfaceRefused as exc:
                raise AdapterRefused("build", exc.code, exc.detail) from None
    words = statuses(project)
    tracker = _tracker(project, words, options) if "tracker" in want else None
    code_host = (_code_host(project, options) if "code_host" in want else None)
    session = (_session(conn, leases, config or {}, wait, options)
               if "session_host" in want else None)
    return Adapters("kimi-code", tracker, code_host, session)


def read_project(config, options=None):
    """The project's config, validated, and its accepted SHA-256 -- from ONE read.

    `config` is the governor's configuration (it names `project` and the hash the
    installer or `ops init` accepted); `options` may name them instead, as the
    family block does. The bytes are read once: the hash is of exactly what is
    validated, so a file cannot be hashed as one text and read as another. A file
    whose hash is not the accepted one, or a project with no accepted hash, is a
    refusal here -- never a silent new rule set (a lane can write the file).

    `gov/wiring.py` reads the board over the same call, so the governor and its
    adapters see one project and one hash.
    """
    import project_config
    options = dict(options or {})
    source = options.get("project")
    if source is None:
        source = (config or {}).get("project")
    if source is None:
        raise AdapterRefused(
            "read_project", ifc.ARGUMENT_MISSING,
            "the kimi-code family is built from the project's config (CFG-1) and "
            "none is named: give 'project' as the config's file or its object")
    try:
        if isinstance(source, dict):
            body = project_config.validate(dict(source))
            mine = hashlib.sha256(
                json.dumps(source, sort_keys=True).encode("utf-8")).hexdigest()
        elif isinstance(source, str) and source.strip():
            path = os.path.abspath(source)
            with open(path, "rb") as handle:
                raw = handle.read(PROJECT_LIMIT + 1)
            if len(raw) > PROJECT_LIMIT:
                raise AdapterRefused("read_project", ifc.SCHEMA_REFUSED,
                                     "the project's config is past %d bytes"
                                     % PROJECT_LIMIT)
            mine = hashlib.sha256(raw).hexdigest()
            body = project_config.validate(_document(raw))
        else:
            raise AdapterRefused("read_project", ifc.ARGUMENT_MISSING,
                                 "project is the config's file path or its object")
        _accepted(config, options, mine)
        return body, mine
    except OSError as exc:
        raise AdapterRefused("read_project", ifc.ADAPTER_UNKNOWN,
                             "the project's config cannot be read (%s)"
                             % type(exc).__name__) from None
    except ifc.InterfaceRefused as exc:
        raise AdapterRefused("read_project", exc.code,
                             "the project's config: %s" % (exc.detail or "")
                             ) from None


def _document(raw):
    """The one JSON document in these bytes, or a named refusal."""
    try:
        body = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError) as exc:
        raise ifc.InterfaceRefused(
            "ProjectConfig", "read", ifc.SCHEMA_REFUSED,
            "the file is not one JSON document (%s)" % type(exc).__name__
        ) from None
    if not isinstance(body, dict):
        raise ifc.InterfaceRefused("ProjectConfig", "read", ifc.SCHEMA_REFUSED,
                                  "the file is not a JSON object")
    return body


def _project(config, options):
    """The family's project: `read_project`, and nothing read twice."""
    return read_project(config, options)[0]


def _accepted(config, options, mine):
    """Compare the file's hash with the one that was accepted, or refuse by name."""
    accepted = options.get("project_sha256")
    if not (isinstance(accepted, str) and accepted.strip()):
        accepted = (config or {}).get("project_sha256")
    where = "the configuration's project_sha256"
    if not isinstance(accepted, str) or not accepted.strip():
        accepted, where = None, "the store's init record"
        state = config.get("state")
        if isinstance(state, str) and state.strip():
            record = os.path.join(os.path.abspath(state), "init.json")
            if os.path.isfile(record):
                try:
                    with open(record, encoding="utf-8-sig") as handle:
                        body = json.load(handle)
                except (OSError, ValueError):
                    body = {}
                if isinstance(body, dict):
                    accepted = body.get("config_sha256")
    if not isinstance(accepted, str) or not accepted.strip():
        raise AdapterRefused(
            "build", ifc.SCHEMA_REFUSED,
            "the project's config has no accepted hash (%s names none and no "
            "init record stands): onboard it with the installer or ops init "
            "first, so a config a lane wrote cannot become the rule set" % where)
    if accepted.strip() != mine:
        raise AdapterRefused(
            "build", ifc.SCHEMA_REFUSED,
            "the project's config is not the one accepted (%s holds %s, the "
            "file is %s): onboarding again is the act that changes it"
            % (where, accepted.strip()[:12], mine[:12]))


def _tracker(project, words, options):
    """`JiraTrackerAdapter`: the REST v3 transport, the project's own link and words.

    r23: the site, the account and the token are **named, never inferred**. The
    site is `tracker_site` (only `https://<label>.atlassian.net` passes the
    transport's own rule); the account is `tracker_account`, the API account's
    e-mail, and never the project's `tracker.owner` (that is the person, not the
    API account); the token is a reader -- `tracker_credential`, or a profile's
    command named by `tracker_credential_profile` in the machine's own map. There
    is no fallback to the code host's profile and no request without a token: a
    missing reader or account is a refusal here, at start.
    """
    import jira_adapter
    import project_config
    kind = project_config.kind_of(project)
    if kind not in KINDS:
        raise AdapterRefused(
            "build", ifc.NOT_IMPLEMENTED,
            "tracker.kind %r has no adapter in this build; kinds it has: %s"
            % (kind, list(KINDS)))
    declared = project.get("tracker") if isinstance(project, dict) else None
    declared = declared if isinstance(declared, dict) else {}
    injected = _resolve(options.get("tracker_transport"), "tracker_transport")
    site = str(options.get("tracker_site") or "").strip()
    account = str(options.get("tracker_account") or "").strip()
    credential = None
    if injected is None:
        # the shipped path: names and a reader are required, and there is no
        # default for any of them (r23 1-3)
        if not site:
            raise AdapterRefused(
                "build", ifc.ARGUMENT_MISSING,
                "the tracker names no site: tracker_site is "
                "https://<label>.atlassian.net (no default is invented)")
        if not account:
            raise AdapterRefused(
                "build", ifc.ARGUMENT_MISSING,
                "the tracker names no account: tracker_account is the API "
                "account's e-mail (never the project's tracker.owner, a person)")
        credential = _tracker_credential(options)
        if credential is None:
            raise AdapterRefused(
                "build", ifc.ARGUMENT_MISSING,
                "the tracker names no credential: tracker_credential (a reader) or "
                "tracker_credential_profile (a name in the machine's map); the "
                "code host's profile is not used for the tracker")
    project_key = str(declared.get("project") or "").strip()
    try:
        # the raw adapter; the tick hands it out via gate.gated_tracker(...)
        return jira_adapter.JiraTrackerAdapter(  # tick: gate.gated_tracker
            transport=injected,
            site=site,
            account=account,
            credential=credential,
            project=project_key,
            owner=str(declared.get("owner") or "").strip(),
            owner_account=str(options.get("tracker_owner_account")
                              or "").strip(),
            cloud_id=str(options.get("tracker_cloud_id") or "").strip(),
            states=declared.get("states") or None,
            blocks_link_config=project_config.adapter_link(project),
            done_statuses=words["done"])
    except RuntimeError as exc:
        # the adapter's own admission of an injected transport (C0): a transport
        # this build may not take is refused here, before any write
        raise AdapterRefused("build", ifc.ADAPTER_REFUSED, str(exc)) from None
    except ifc.InterfaceRefused as exc:
        raise AdapterRefused("build", exc.code, exc.detail) from None


def _tracker_credential(options):
    """A reader for the tracker's API token: its own key or profile, never the
    code host's (r23 1)."""
    given = options.get("tracker_credential")
    if given is not None:
        reader = _resolve(given, "tracker_credential")
        if not callable(reader):
            raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                                 "tracker_credential is a reader, not a value")
        return reader
    profile = options.get("tracker_credential_profile")
    if not profile or not isinstance(profile, str):
        return None
    profiles = _profiles(options.get("credential_profiles"))
    if profile not in profiles:
        raise AdapterRefused(
            "build", ifc.ADAPTER_REFUSED,
            "tracker credential profile %r is named and the machine's mapping "
            "holds no command for it (profiles it holds: %s)"
            % (profile, sorted(profiles)))
    return _reader(profile, profiles[profile])


def _code_host(project, options):
    """`bar.hosts.build`: the platform's host over the transport this process holds."""
    from bar import hosts
    name = project["code"]["host"]
    repo = project["code"].get("repo")
    if name not in HOSTS:
        raise AdapterRefused(
            "build", ifc.NOT_IMPLEMENTED,
            "code.host %r has no adapter in this build; hosts it has: %s"
            % (name, list(HOSTS)))
    if not isinstance(repo, str) or not repo.strip():
        raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                             "code.repo: a code host reads one repository")
    transport = _resolve(options.get("code_transport"), "code_transport")
    if transport is None:
        # the shipped transport: https only, the platform's certificate checked,
        # no redirect followed, one time limit, an answer of bounded size
        import http_transport
        transport = http_transport.HTTPTransport()
    if not callable(transport):
        raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                             "code_transport is a callable that answers a request, "
                             "not a value")
    credential = _credential(options)
    transport = _observe(transport, credential)
    # The project names the account that alone may merge; the host reads its
    # rules against it. A project that names none passes "" and the host answers
    # the setting unknown -- dispatch then refuses it by name, never a guess.
    owner = project["code"].get("owner")
    owner = owner.strip() if isinstance(owner, str) else ""
    try:
        return hosts.build(name, transport, repo.strip(), credential=credential,
                           principal=str(options.get("code_principal") or ""),
                           owner=owner)
    except hosts.TransportRefused as exc:
        raise AdapterRefused("build", ifc.ADAPTER_UNKNOWN, str(exc)) from None


def _credential(options):
    """A reader for the code host's bearer: injected, or a named profile's command."""
    given = options.get("code_credential")
    if given is not None:
        reader = _resolve(given, "code_credential")
        if not callable(reader):
            raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                                 "code_credential is a reader, not a value")
        return reader
    profile = options.get("credential_profile")
    if not profile or not isinstance(profile, str):
        raise AdapterRefused(
            "build", ifc.ADAPTER_REFUSED,
            "code.host needs a credential: the block names no credential_profile "
            "and no code_credential reader (a profile's name, never its value)")
    profiles = _profiles(options.get("credential_profiles"))
    if profile not in profiles:
        raise AdapterRefused(
            "build", ifc.ADAPTER_REFUSED,
            "credential profile %r is named and the machine's mapping holds no "
            "command for it (profiles it holds: %s)"
            % (profile, sorted(profiles)))
    return _reader(profile, profiles[profile])


def _profiles(value):
    """The machine's name-to-argv mapping; each name is a command that prints one."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                             "credential_profiles maps a name to an argv list")
    out = {}
    for name, argv in value.items():
        if not isinstance(name, str) or not name.strip():
            raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                                 "credential_profiles names a profile as text")
        if isinstance(argv, str) or not isinstance(argv, (list, tuple)) \
                or not argv or any(not isinstance(part, str) or not part
                                   for part in argv):
            raise AdapterRefused(
                "build", ifc.ARGUMENT_MISSING,
                "credential_profiles[%r] is an argv list of non-empty texts"
                % (name,))
        out[name] = tuple(argv)
    return out


class _Profile:
    """One profile's command, run when its answer is not in hand.

    The answer lives in this object -- this process's memory -- for
    `CREDENTIAL_TTL_S` at most, and `invalidate()` drops it (a 401 says the
    credential is not the one to keep). It is never written anywhere.
    """

    def __init__(self, name, argv, clock=None):
        self.name = name
        self.argv = argv
        self._clock = clock or time.monotonic
        self._value = None
        self._at = None

    def __call__(self):
        now = self._clock()
        if self._value is not None and self._at is not None                 and now - self._at < CREDENTIAL_TTL_S:
            return self._value
        value = self._run()
        self._value, self._at = value, now
        return value

    def invalidate(self):
        self._value = None
        self._at = None

    def _run(self):
        name, argv = self.name, self.argv
        try:
            done = subprocess.run(list(argv), capture_output=True,
                                  timeout=CREDENTIAL_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            raise ifc.InterfaceRefused(
                INTERFACE, "credential", ifc.ADAPTER_REFUSED,
                "credential profile %r did not answer within %gs"
                % (name, CREDENTIAL_TIMEOUT_S)) from None
        except OSError as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "credential", ifc.ADAPTER_REFUSED,
                "credential profile %r could not be run (%s)"
                % (name, type(exc).__name__)) from None
        if done.returncode != 0:
            raise ifc.InterfaceRefused(
                INTERFACE, "credential", ifc.ADAPTER_REFUSED,
                "credential profile %r exited with %d; its output is not "
                "repeated" % (name, done.returncode))
        text = (done.stdout or b"")[:CREDENTIAL_OUTPUT_LIMIT].decode(
            "utf-8", "replace")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            raise ifc.InterfaceRefused(
                INTERFACE, "credential", ifc.ADAPTER_REFUSED,
                "credential profile %r answered nothing" % (name,))
        if len(lines) > 1:
            raise ifc.InterfaceRefused(
                INTERFACE, "credential", ifc.ADAPTER_REFUSED,
                "credential profile %r answered %d lines; a credential is one"
                % (name, len(lines)))
        return lines[0]


def _reader(name, argv):
    return _Profile(name, argv)


#: Every 429 the code host answered, as this process's transport saw it. The
#: tick drains it (`take_rate_limits`) and writes one event per reply: OPS-1's
#: figure, fed by the platform's own status and never by a provider's failure.
_RATE_LIMITS = []
_RATE_LIMITS_LOCK = threading.Lock()
#: Where a platform states the wait in its body (no header reaches `Answer`).
RETRY_AFTER_KEYS = ("retry_after", "retry-after", "retry_after_s",
                    "rate_limit_reset", "x-ratelimit-reset")
_HEADER_RETRY_AFTER = "retry-after"


def take_rate_limits():
    """The 429 replies since the last call, oldest first (the tick's figure)."""
    with _RATE_LIMITS_LOCK:
        taken = list(_RATE_LIMITS)
        del _RATE_LIMITS[:]
    return taken


def _retry_after(answer):
    """The wait the platform stated, from its body; None when it stated none.

    `session_host.Answer` carries the status and the parsed body, not the
    headers, so a `Retry-After` header is not readable here and the body's own
    field is what is recorded — with the source named, so nobody reads a
    missing number as a zero.
    """
    import time as _time
    body = getattr(answer, "body", None)
    value = None
    if isinstance(body, dict):
        for key in RETRY_AFTER_KEYS:
            if key in body:
                value = body.get(key)
                break
    number = None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            number = float(value) if value is not None else None
        except (TypeError, ValueError):
            number = None
    else:
        number = float(value)
    return {"retry_after_s": number,
            "retry_after_source": "the body" if number is not None
            else "not stated (the answer carries no headers)",
            "at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())}


def _observe(transport, *readers):
    """The transport a 401 and a 429 pass through.

    A 401 drops the kept credential; nothing is guessed from the body — the
    status is the platform's own word, and the next call fetches the credential
    again. A 429 is remembered with the wait the platform stated, for the
    tick's own figure.
    """
    def call(method, url, headers, body=None):
        answer = transport(method, url, headers, body)
        status = int(getattr(answer, "status", 0) or 0)
        if status == 401:
            for reader in readers:
                drop = getattr(reader, "invalidate", None)
                if callable(drop):
                    drop()
        elif status == 429:
            entry = _retry_after(answer)
            entry["url"] = str(url)[:200]
            with _RATE_LIMITS_LOCK:
                _RATE_LIMITS.append(entry)
        return answer
    call.inner = transport
    return call


def _resolve_once(profiles):
    """At start every named profile is resolved once and thrown away."""
    for name in sorted(profiles):
        _reader(name, profiles[name])()


def _session(conn, leases, config, wait, options):
    """`SessionHost` over the host's own instance record and bearer (SES-1)."""
    import host_instances
    import session_host
    root = options.get("session_root")
    token = options.get("session_token")
    if root or token:
        instances = host_instances.HostInstances(root=root, token_path=token)
    else:
        instances = host_instances.HostInstances()
    if not instances.token():
        # the bearer is the credential here; it is read stripped by the shipped
        # reader to answer one question, and no copy is kept
        raise AdapterRefused(
            "build", ifc.ADAPTER_REFUSED,
            "the session host's bearer is not readable beside its instance "
            "records (%s): the governor starts no lane without it"
            % instances.token_path.name)
    transport = _resolve(options.get("session_transport"), "session_transport")
    if transport is not None and not callable(transport):
        raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                             "session_transport is a callable that answers a "
                             "request, not a value")
    adapter = session_host.SessionHost(
        instances, transport=transport, conn=conn,
        slots=session_host.SlotGate(leases) if leases is not None else None,
        pages=config.get("host_pages"),
        rehearsal=bool(config.get("rehearsal")),
        wait=wait or (lambda seconds: None))
    try:
        # the instance the lane's turns run in: a start writes its process on
        # the lane's lease (GOV-4's tree's root; the killer never ends it)
        adapter.instance = instances.read()
    except Exception:                          # noqa: BLE001 - a start refuses
        adapter.instance = None
    return adapter


def _resolve(value, what):
    """A transport, a reader or a source: an object, or `module:attr` naming a factory.

    A name is called once, here, and its answer is what the adapter takes; a
    factory that raises or answers nothing is a refusal at start, never a call
    that fails later. An object is used as it stands — the caller checks the
    shape it needs (`_credential`, `_code_host`) before anything is written.
    """
    if value is None or not isinstance(value, str):
        return value
    if ":" not in value:
        raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                             "%s is an object or a module:attr name" % what)
    module_name, _, attr = value.strip().rpartition(":")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:                   # noqa: BLE001 - named, never a trace
        raise AdapterRefused("build", ifc.ADAPTER_UNKNOWN,
                             "%s names %r, which cannot be imported (%s)"
                             % (what, module_name, type(exc).__name__)) from None
    factory = getattr(module, attr.strip(), None)
    if not callable(factory):
        raise AdapterRefused("build", ifc.ADAPTER_UNKNOWN,
                             "%s names %r, which is no callable"
                             % (what, value))
    try:
        made = factory()
    except Exception as exc:                   # noqa: BLE001 - named, never a trace
        raise AdapterRefused("build", ifc.ADAPTER_REFUSED,
                             "%s names %r, which refused to make one (%s)"
                             % (what, value, type(exc).__name__)) from None
    if made is None:
        raise AdapterRefused("build", ifc.ADAPTER_REFUSED,
                             "%s names %r, which answered nothing"
                             % (what, value))
    return made
