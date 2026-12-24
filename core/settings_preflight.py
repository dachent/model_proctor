#!/usr/bin/env python3
"""settings_preflight — CFG-2: one setting, one reason, and the dispatch.

The preflight reads the settings a project relies on and answers one question:
may this project be dispatched to, and if not, which setting says no. What it
reads, from the plan's own sentence (CFG-2, line 185):

  * on `main`: no direct push, and merge restricted to the owner;
  * on `main`, on every configured `integration/*` ref and on every
    `settings.release_refs` entry of the project config: change by PR only,
    required CI enforced, no force-push, no deletion, and the governor's approval
    or check required (a rule with no effect is stated `absent`, never `present`);
  * on the tracker: `done_statuses` (the names of the done-category statuses, one
    per line) and one `owner_only:<status>` for **each** name — a transition
    nobody restricted is the one a Done slips through — plus
    `transition_automations_off` and `smart_commits_off`.

Every one of those is **mandatory and not waivable**: absent, stated as not
wanted, unreadable after MRG-4's retries, drifted since the last accepted read, or
readable with its outcome not shown (`unknown`, R22) refuses the dispatch, and the
refusal names the setting and its ref. The five reasons are separate fields
(R-S2-3), so the ledger can count them apart. A configured ref that no read
answers is `unreadable` with its state `unknown`, never a branch with no
restrictions.

**Drift is against the last accepted value, and it holds** (lead ruling 3). The
baseline is the read of the last run in which every mandatory setting was present
as wanted; a run that refused never becomes the baseline, so a loosened protection
keeps refusing for as long as it is loosened, however many ticks pass. The two
ways out are the configuration's own: the setting goes back to the baseline value,
or a live typed owner grant (`core/grant_register.py`) covers
`settings:<ref>:<setting>` — and when that grant expires the refusal is back,
because the baseline never moved. A grant is the only exception, and it is an
exception for drift alone: absent, unknown, not wanted and unreadable are not
grantable. The first read of a project has no baseline; it is accepted only when
every mandatory setting is present.

Four optional settings (CFG-2's own list) are reported, never enforced: the
project may state one as not wanted, and the report then carries the project's
preference **beside the state the platform actually shows** — a setting still
enforced reads `present`, never `absent` and never "enforced by the harness"
(R22).

MRG-4's cadence is a parameter, not a clock here: a read that fails is tried
`tries` times (3 by default) and the first good read wins, so one failed read does
not stop dispatch; a ref that fails every try is `unreadable` for each of its
mandatory settings, and the next run that reads it again comes back normally.

The verdict is data (`Report`), and the dispatch guard is one call
(`refuse_or_run`) that raises `policy_refused` naming the first refusal. The
record is one `decision` event through `StateCommands.apply`; the next run
compares its read with that event's baseline, which is the only way drift is
observable.

Refusal codes are the interface's own (R-S2-3, the lead's F7): `policy_refused`
for the verdict, `schema_refused` for a read or a config of the wrong shape,
`request_invalid` for a request with no subject, `argument_missing` for a
parameter that is not what it claims.

Stdlib only, Python 3.10.

CLI (a verdict over one recorded read, which is what a fixture can carry):
  python core/settings_preflight.py --input <read.json>
"""
import argparse
import copy
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import project_config  # noqa: E402

INTERFACE = "SettingsPreflight"
SCHEMA = "bvh.settings-preflight/v1"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-cfg-2-settings-preflight",)

# The verbs this module answers through StateCommands.
HANDLER_VERBS = ("settings_preflight",)

MAIN = "main"
TRACKER = ""
KINDS = ("main", "integration", "release")

# CFG-2's mandatory settings, by where they live.
MAIN_SETTINGS = ("no_direct_push", "owner_only_merge")
REF_SETTINGS = ("pr_only", "required_checks", "no_force_push", "no_deletion",
                "governor_approval")
DONE_STATUSES = "done_statuses"
OWNER_ONLY = "owner_only:"
TRACKER_SETTINGS = (DONE_STATUSES, "transition_automations_off",
                    "smart_commits_off")

# CFG-2's optional settings: reported beside the project's preference, never
# enforced. `closure_record_validator` is the tracker's own.
OPTIONAL_SETTINGS = ("head_up_to_date", "native_merge_queue",
                     "integration_ref_creation", "closure_record_validator")
TRACKER_OPTIONAL = ("closure_record_validator",)

# The five reasons a mandatory setting can refuse, counted apart (R-S2-3).
REASONS = ("absent", "not_wanted", "unreadable", "drifted", "unknown")

# MRG-4: a read that fails is tried 3 times within a minute.
MAX_TRIES = 3

# The one reason a typed grant may cover (MRG-4's drift exception).
GRANTABLE = ("drifted",)


def _refuse(call, code, detail=None):
    raise ifc.InterfaceRefused(INTERFACE, call, code, detail)


def stated_names(kind):
    """The mandatory settings a ref of this kind must state, in read order."""
    if kind == "main":
        return MAIN_SETTINGS + REF_SETTINGS
    if kind == "tracker":
        return TRACKER_SETTINGS
    return REF_SETTINGS


def done_statuses(value):
    """The done-category status names the platform states, one per line."""
    if not isinstance(value, str):
        return ()
    return tuple(name.strip() for name in value.splitlines() if name.strip())


def tracker_names(observed):
    """Every mandatory tracker setting: the three own ones, then one per status.

    `observed` is what the tracker stated for `done_statuses`, or None.
    """
    view = observed.get(DONE_STATUSES)
    names = list(TRACKER_SETTINGS)
    if view is not None and view.state == "present":
        names.extend(OWNER_ONLY + status for status in done_statuses(view.value))
    return tuple(names)


@dataclass(frozen=True)
class Read:
    """What one read answered: the settings, or the code that stopped it."""
    kind: str
    ref: str
    settings: tuple = ()
    error: str = ""
    detail: str = ""
    tries: int = 0


@dataclass(frozen=True)
class Refusal:
    """One setting that refuses the dispatch, and why."""
    setting: str
    reason: str
    ref: str
    kind: str
    state: str = ""
    value: object = None
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Granted:
    """A refusal a live typed owner grant covered (drift only)."""
    setting: str
    ref: str
    grant_id: str
    expires_at: object = None


@dataclass(frozen=True)
class OptionalView:
    """An optional setting as the project stated it, beside what was observed."""
    setting: str
    preference: str
    state: str
    value: object = None
    ref: str = ""


@dataclass(frozen=True)
class Report:
    ok: bool
    project_id: str
    refused: tuple = ()
    granted: tuple = ()
    optional: tuple = ()
    counted: dict = field(default_factory=dict)
    read: dict = field(default_factory=dict)          # ref -> {name: [state, value]}
    baseline: dict = field(default_factory=dict)      # the last accepted read
    tries: dict = field(default_factory=dict)         # ref -> attempts
    refs: tuple = ()                                  # ((kind, ref), ...)

    def as_dict(self):
        return {"schema": SCHEMA, "project_id": self.project_id,
                "ok": self.ok,
                "refused": [{"setting": one.setting, "reason": one.reason,
                             "ref": one.ref, "kind": one.kind,
                             "state": one.state, "value": one.value,
                             "detail": dict(one.detail)}
                            for one in self.refused],
                "granted": [{"setting": one.setting, "ref": one.ref,
                             "grant_id": one.grant_id,
                             "expires_at": one.expires_at}
                            for one in self.granted],
                "counted": dict(self.counted),
                "optional": [{"setting": one.setting,
                              "preference": one.preference,
                              "observed": one.state, "value": one.value,
                              "ref": one.ref,
                              "note": "the project's stated preference, "
                                      "beside the state the platform shows"}
                             for one in self.optional],
                "read": _plain(self.read),
                "baseline": _plain(self.baseline),
                "tries": dict(self.tries),
                "refs": [[kind, ref] for kind, ref in self.refs]}

    def __repr__(self):
        return ("Report(ok=%r, refused=%r, granted=%r, optional=%r)"
                % (self.ok, [(one.setting, one.reason, one.ref)
                             for one in self.refused],
                   [(one.setting, one.grant_id) for one in self.granted],
                   [(one.setting, one.preference, one.state)
                    for one in self.optional]))


def _plain(rows):
    return {ref: {name: list(pair) for name, pair in entries.items()}
            for ref, entries in rows.items()}


# -- the refs -----------------------------------------------------------------

def governed_refs(config, *, integration=()):
    """`main` from the config's own default branch, then the configured release
    refs (`settings.release_refs`, a list) and the integration refs the caller
    names (one per sprint; the config has no home for those)."""
    code = (config or {}).get("code") or {}
    main = code.get("default_branch") or MAIN
    refs = [("main", _text("governed_refs", "main", main))]
    for ref in _refs("integration", integration):
        refs.append(("integration", ref))
    settings = (config or {}).get("settings")
    if not isinstance(settings, dict):
        _refuse("governed_refs", ifc.SCHEMA_REFUSED,
                "settings.release_refs is required: the refs the project "
                "releases from, as a list (empty when it has none)")
    release = settings.get("release_refs")
    if not isinstance(release, list):
        _refuse("governed_refs", ifc.SCHEMA_REFUSED,
                "settings.release_refs is a list of ref names or patterns, "
                "empty when the project has none")
    for ref in _refs("release", release):
        refs.append(("release", ref))
    return tuple(refs)


def _refs(kind, values):
    if values is None:
        return []
    if isinstance(values, str):
        values = (values,)
    try:
        listed = list(values)
    except TypeError:
        _refuse("governed_refs", ifc.ARGUMENT_MISSING,
                "%s refs are a list of ref names" % kind)
    return [_text("governed_refs", kind, ref) for ref in listed]


def _text(call, name, value):
    if not isinstance(value, str) or not value.strip():
        _refuse(call, ifc.ARGUMENT_MISSING, "%s is a non-empty string" % name)
    return value


def _validated(config):
    """The project config, validated by P1's one validator.

    `settings` is S-PLN-B's key to add (the lead's ruling of 2026-12-24 gives the
    release refs there). Until that validator knows it, its refusal of the unknown
    key is answered by validating the rest of the config and carrying the block
    beside it; every other refusal comes back untouched, and the moment the
    validator accepts the key the first call is the one that runs.
    """
    try:
        return project_config.validate(config)
    except ifc.InterfaceRefused as exc:
        if "settings" not in str(exc) or "unknown key" not in str(exc):
            raise
        rest = {name: value for name, value in config.items()
                if name != "settings"}
        validated = project_config.validate(rest)
        if "settings" in config:
            validated["settings"] = config["settings"]
        return validated


# -- the reads ----------------------------------------------------------------

def _checked(name, stated):
    """One read's answer: SettingViews, a closed state, one per name."""
    if not isinstance(stated, (list, tuple)) or not stated:
        _refuse("reads", ifc.SCHEMA_REFUSED,
                "%s stated no setting at all: an empty read is not 'all "
                "present'" % (name or "the tracker"))
    out, seen = [], set()
    for one in stated:
        if not isinstance(one, ifc.SettingView):
            _refuse("reads", ifc.SCHEMA_REFUSED,
                    "%s answered %r, not a SettingView" % (name, one))
        if one.state not in ifc.SETTING_STATES:
            _refuse("reads", ifc.SCHEMA_REFUSED,
                    "%s states %r as %r, not one of %s"
                    % (name, one.name, one.state, list(ifc.SETTING_STATES)))
        if one.name in seen:
            _refuse("reads", ifc.SCHEMA_REFUSED,
                    "%s states %r twice" % (name, one.name))
        seen.add(one.name)
        out.append(one)
    return tuple(out)


def reads(host, tracker, refs, *, tries=MAX_TRIES, wait=0.0, sleep=None):
    """Read every governed ref and the tracker, MRG-4's retries included."""
    _whole("reads", "tries", tries)
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or wait < 0:
        _refuse("reads", ifc.ARGUMENT_MISSING, "wait is a number of seconds")
    sleep = sleep or time.sleep
    out = []
    for kind, ref in refs:
        out.append(_one_read(kind, ref,
                             lambda: _checked(ref, host.read_settings(ref)),
                             tries=tries, wait=wait, sleep=sleep))
    out.append(_one_read("tracker", TRACKER,
                         lambda: _checked("the tracker", tracker.read_settings()),
                         tries=tries, wait=wait, sleep=sleep))
    return tuple(out)


def _one_read(kind, ref, call, *, tries, wait, sleep):
    """One read, tried `tries` times; the first good read wins (MRG-4)."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return Read(kind, ref, settings=call(), tries=attempt)
        except ifc.InterfaceRefused as exc:
            error, detail = exc.code, exc.detail or ""
        except Exception as exc:                      # noqa: BLE001
            # a read that crashes is a read nobody got, never a clean branch
            error, detail = ifc.ADAPTER_UNKNOWN, "%s: %s" % (
                type(exc).__name__, exc)
        if attempt >= tries:
            return Read(kind, ref, error=error, detail=detail, tries=attempt)
        if wait:
            sleep(wait)


def _whole(call, name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        _refuse(call, ifc.ARGUMENT_MISSING,
                "%s is a whole number of at least 1" % name)


# -- the verdict ---------------------------------------------------------------

def judge(one_reads, *, not_wanted=(), baseline=None, grants=None,
          project_id=None):
    """The verdict over what was read: present-as-wanted, or refusal by name."""
    declared = _declared(not_wanted)
    kept = _baseline(baseline)
    refused, granted, optional = [], [], []
    observed = {}
    counted = dict.fromkeys(REASONS, 0)
    tries, refs, read = {}, [], {}
    for one in one_reads:
        key = one.ref
        refs.append((one.kind, one.ref))
        tries[key] = one.tries
        read[key] = {}
        if one.error:
            for name in stated_names(one.kind):
                refused.append(_refusal(name, "unreadable", one, None,
                                        state="unknown",
                                        detail={"code": one.error,
                                                "why": one.detail or one.error}))
            continue
        for view in one.settings:
            read[key][view.name] = [view.state, view.value]
            observed[(key, view.name)] = view
        if one.kind == "tracker":
            names = tracker_names({view.name: view for view in one.settings})
        else:
            names = stated_names(one.kind)
        for name in names:
            why = _why(one, name, declared, kept, observed)
            if why is None:
                continue
            if why.reason in GRANTABLE:
                covered = _covered(grants, why)
                if covered is not None:
                    granted.append(covered)
                    continue
            refused.append(why)
    for one in refused:
        counted[one.reason] += 1
    optional = _optional(one_reads, declared, observed)
    verdict = Report(ok=not refused, project_id=project_id or "",
                     refused=tuple(refused), granted=tuple(granted),
                     optional=tuple(optional), counted=counted, read=read,
                     tries=tries, refs=tuple(refs))
    if verdict.ok and not granted:
        # the last accepted read: a refused run or a granted one never moves it
        verdict = _with_baseline(verdict, _accepted(read, one_reads))
    else:
        verdict = _with_baseline(verdict, kept)
    return verdict


def _with_baseline(verdict, baseline):
    return Report(verdict.ok, verdict.project_id, verdict.refused,
                  verdict.granted, verdict.optional, verdict.counted,
                  verdict.read, baseline, verdict.tries, verdict.refs)


def _accepted(read, one_reads):
    """The baseline a fully accepted run records: every mandatory setting, present."""
    accepted = {}
    for one in one_reads:
        if one.error:
            continue
        names = stated_names(one.kind) if one.kind != "tracker" \
            else tracker_names({(name): view for name, view in
                                ((view.name, view) for view in one.settings)})
        rows = read.get(one.ref) or {}
        for name in names:
            pair = rows.get(name)
            if pair and pair[0] == "present":
                accepted.setdefault(one.ref, {})[name] = list(pair)
    return accepted


def _baseline(value):
    """A baseline somebody handed in: an object of ref -> name -> [state, value]."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        _refuse("judge", ifc.SCHEMA_REFUSED,
                "the baseline is an object of ref -> setting -> [state, value]")
    out = {}
    for ref, rows in value.items():
        if not isinstance(ref, str) or not isinstance(rows, dict):
            _refuse("judge", ifc.SCHEMA_REFUSED,
                    "the baseline is an object of ref -> setting -> [state, value]")
        out[ref] = {}
        for name, pair in rows.items():
            if not isinstance(name, str) or not isinstance(pair, (list, tuple)) \
                    or len(pair) != 2 or pair[0] not in ifc.SETTING_STATES:
                _refuse("judge", ifc.SCHEMA_REFUSED,
                        "the baseline entry for %r is [state, value]" % (name,))
            out[ref][name] = [pair[0], pair[1]]
    return out


def _declared(not_wanted):
    """The project's stated preferences, as {name: 'not wanted'}."""
    if isinstance(not_wanted, str):
        not_wanted = (not_wanted,)
    if isinstance(not_wanted, dict) or not hasattr(not_wanted, "__iter__"):
        _refuse("judge", ifc.ARGUMENT_MISSING,
                "not_wanted is a list of setting names the project states as "
                "not wanted")
    out = {}
    for name in list(not_wanted or ()):
        _text("judge", "not_wanted", name)
        if name not in (stated_names("main") + TRACKER_SETTINGS
                        + OPTIONAL_SETTINGS) and not name.startswith(OWNER_ONLY):
            _refuse("judge", ifc.SCHEMA_REFUSED,
                    "%r is not a setting this preflight reads" % (name,))
        out[name] = "not wanted"
    return out


def _why(one, name, declared, baseline, observed):
    """One mandatory setting's answer: None when it is present as wanted."""
    view = observed.get((one.ref, name))
    if name in declared:
        return _refusal(name, "not_wanted", one, view,
                        detail={"why": "the project states it as not wanted, "
                                       "and a mandatory setting is not "
                                       "waivable"})
    if view is None:
        return _refusal(name, "absent", one, None,
                        detail={"why": "not stated"})
    if view.state == "unknown":
        return _refusal(name, "unknown", one, view,
                        detail={"why": "readable, and the outcome was not "
                                       "shown (R22)"})
    if view.state != "present":
        return _refusal(name, "absent", one, view,
                        detail={"why": "stated %r" % view.state})
    if name == DONE_STATUSES and not done_statuses(view.value):
        # a rule with no effect is an absent rule (lead ruling 5)
        return _refusal(name, "absent", one, view,
                        detail={"why": "states no done-category status, so no "
                                       "transition is restricted"})
    was = (baseline.get(one.ref) or {}).get(name)
    if isinstance(was, (list, tuple)) and len(was) == 2 \
            and was[0] == "present" and was[1] != view.value:
        return _refusal(name, "drifted", one, view,
                        detail={"was": was[1],
                                "why": "changed since the last accepted read "
                                       "(MRG-4); the last accepted value is the "
                                       "baseline until it returns or a grant "
                                       "covers the change"})
    return None


def _covered(grants, why):
    """A live typed owner grant for this setting, or None."""
    if grants is None:
        return None
    scope = "settings:%s:%s" % (why.ref or "tracker", why.setting)
    try:
        grant = grants.require_grant(scope)
    except ifc.InterfaceRefused:
        return None
    except Exception:                                 # noqa: BLE001
        # a register that cannot answer covers nothing
        return None
    if grant is None:
        return None
    return Granted(why.setting, why.ref, getattr(grant, "grant_id", ""),
                   getattr(grant, "expires_at", None))


def _refusal(name, reason, one, view, state=None, detail=None):
    if state is None:
        state = view.state if view is not None else "absent"
    return Refusal(name, reason, one.ref, one.kind, state=state,
                   value=(view.value if view is not None else None),
                   detail=dict(detail or {}))


def _optional(one_reads, declared, observed):
    """Every optional setting the project stated, beside what was observed."""
    out = []
    for name in OPTIONAL_SETTINGS:
        if name not in declared:
            continue
        home = "tracker" if name in TRACKER_OPTIONAL else None
        found = None
        for one in one_reads:
            if home is not None and one.kind != home:
                continue
            if one.error:
                continue
            view = observed.get((one.ref, name))
            if view is not None and found is None:
                found = (one.ref, view)
        if found is None:
            out.append(OptionalView(name, declared[name], "unknown", None, ""))
        else:
            out.append(OptionalView(name, declared[name], found[1].state,
                                    found[1].value, found[0]))
    return out


def preflight(host, tracker, config, *, integration=(), not_wanted=(),
              baseline=None, grants=None, tries=MAX_TRIES, wait=0.0,
              sleep=None):
    """Read and judge one project's settings. A config that does not validate
    is refused here, before any read (STO-7: dispatch to it is refused)."""
    if not isinstance(config, dict):
        _refuse("preflight", ifc.ARGUMENT_MISSING,
                "the validated project config is required")
    validated = _validated(config)
    refs = governed_refs(validated, integration=integration)
    one_reads = reads(host, tracker, refs, tries=tries, wait=wait, sleep=sleep)
    return judge(one_reads, not_wanted=not_wanted, baseline=baseline,
                 grants=grants, project_id=validated["project_id"])


def refuse_or_run(host, tracker, config, *, integration=(), not_wanted=(),
                  baseline=None, grants=None, tries=MAX_TRIES, wait=0.0,
                  sleep=None):
    """The dispatch guard: the report when the project may run, a refusal
    naming the setting when it may not."""
    report = preflight(host, tracker, config, integration=integration,
                       not_wanted=not_wanted, baseline=baseline,
                       grants=grants, tries=tries, wait=wait, sleep=sleep)
    if report.ok:
        return report
    first = report.refused[0]
    refusal = ifc.InterfaceRefused(
        INTERFACE, "refuse_or_run", ifc.POLICY_REFUSED,
        "%s (%s)%s: %s"
        % (first.setting, first.reason,
           (" on " + first.ref) if first.ref else " on the tracker",
           first.detail.get("why", "")))
    refusal.report = report
    raise refusal


# -- the record ---------------------------------------------------------------

class SettingsHandlers(object):
    """The one verb the preflight adds to `StateCommands`, and its record.

    The handler writes its `decision` event on the connection it is given; it
    opens, commits and publishes nothing. The baseline is the last event's, so a
    change between two ticks is visible as drift without a second store, and a
    refused tick leaves the baseline where it was.
    """

    def __init__(self, host, tracker, config, *, integration=(), not_wanted=(),
                 grants=None, tries=MAX_TRIES, wait=0.0, sleep=None,
                 clock=None):
        self.host = host
        self.tracker = tracker
        self.config = config
        self.integration = tuple(integration or ())
        self.not_wanted = tuple(not_wanted or ())
        self.grants = grants
        self.tries = tries
        self.wait = wait
        self.sleep = sleep
        self._clock = clock

    def mapping(self):
        return {verb: getattr(self, verb) for verb in HANDLER_VERBS}

    def settings_preflight(self, conn, ledger, request):
        payload = getattr(request, "payload", None) or {}
        project = payload.get("project_id")
        if not isinstance(project, str) or not project.strip():
            raise ifc.InterfaceRefused(
                INTERFACE, "settings_preflight", ifc.REQUEST_INVALID,
                "the payload names the project_id the verdict belongs to")
        tries = payload.get("tries", self.tries)
        report = preflight(self.host, self.tracker, self.config,
                           integration=self.integration,
                           not_wanted=self.not_wanted,
                           baseline=self._baseline(ledger, project),
                           grants=self.grants, tries=tries, wait=self.wait,
                           sleep=self.sleep)
        body = report.as_dict()
        event = ifc.Event(
            event_id=_event_id(request, project, body),
            kind="decision", entity_type="settings_preflight",
            entity_id=project, at=_utc(self._clock), actor="governor",
            actor_role="governor", register_revision=request.register_revision,
            payload=body)
        ledger.append(conn, event,
                      ledger.current_revision(conn, "settings_preflight",
                                              project))
        body["event_id"] = event.event_id
        return body

    @staticmethod
    def _baseline(ledger, project):
        rows = ledger.events("settings_preflight", project)
        if not rows:
            return {}
        last = rows[-1].payload or {}
        kept = last.get("baseline")
        return kept if isinstance(kept, dict) else {}


def _event_id(request, project, body):
    """One id per (request, project, read): a replay cannot mint a second."""
    seed = "%s:%s:%s:%s" % (request.sid, request.request_id, project,
                            json.dumps(body.get("read"), sort_keys=True))
    return "settings-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _utc(clock):
    import datetime
    moment = clock() if callable(clock) else None
    if moment is None:
        moment = datetime.datetime.now(datetime.timezone.utc).timestamp()
    return datetime.datetime.fromtimestamp(
        float(moment), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


# -- the recorded read, for the CLI and for a fixture -------------------------

DOCUMENT_KEYS = ("schema", "project_id", "refs", "read", "tracker",
                 "not_wanted", "baseline")


def _rows(where, value):
    if not isinstance(value, list) or not value:
        _refuse("from_document", ifc.SCHEMA_REFUSED,
                "%s is a list with at least one setting" % where)
    out = []
    for row in value:
        if not isinstance(row, dict):
            _refuse("from_document", ifc.SCHEMA_REFUSED,
                    "every setting of %s is an object" % where)
        unknown = sorted(set(row) - {"name", "state", "value"})
        if unknown:
            _refuse("from_document", ifc.SCHEMA_REFUSED,
                    "%s: unknown key %s" % (where, unknown))
        name = _text("from_document", where + ".name", row.get("name"))
        state = row.get("state")
        if state not in ifc.SETTING_STATES:
            _refuse("from_document", ifc.SCHEMA_REFUSED,
                    "%s: %r is not one of %s"
                    % (where, state, list(ifc.SETTING_STATES)))
        value = row.get("value")
        if value is not None and not isinstance(value, str):
            _refuse("from_document", ifc.SCHEMA_REFUSED,
                    "%s: value is the platform's own words, or null" % where)
        out.append(ifc.SettingView(name, state, value))
    return tuple(out)


def from_document(document):
    """A recorded read -> what `judge` takes. A wrong shape is refused."""
    if not isinstance(document, dict):
        _refuse("from_document", ifc.SCHEMA_REFUSED,
                "the document is an object")
    unknown = sorted(set(document) - set(DOCUMENT_KEYS))
    if unknown:
        _refuse("from_document", ifc.SCHEMA_REFUSED,
                "unknown key: %s" % unknown)
    if document.get("schema") != SCHEMA:
        _refuse("from_document", ifc.SCHEMA_REFUSED,
                "schema must be %r" % SCHEMA)
    refs_doc = document.get("refs")
    if not isinstance(refs_doc, dict):
        _refuse("from_document", ifc.SCHEMA_REFUSED, "refs is an object")
    unknown = sorted(set(refs_doc) - set(KINDS))
    if unknown:
        _refuse("from_document", ifc.SCHEMA_REFUSED,
                "refs: unknown key %s" % unknown)
    main = _text("from_document", "refs.main", refs_doc.get("main"))
    integration = _refs("integration", refs_doc.get("integration") or [])
    release = _refs("release", refs_doc.get("release") or [])
    read = document.get("read")
    if not isinstance(read, dict):
        _refuse("from_document", ifc.SCHEMA_REFUSED, "read is an object")
    one_reads = []
    pairs = [("main", main)] + [("integration", ref) for ref in integration] + \
        [("release", ref) for ref in release]
    for kind, ref in pairs:
        if ref not in read:
            _refuse("from_document", ifc.SCHEMA_REFUSED,
                    "no read for the configured ref %r" % (ref,))
        one_reads.append(Read(kind, ref, settings=_rows(ref, read.get(ref)),
                              tries=1))
    one_reads.append(Read("tracker", TRACKER,
                          settings=_rows("the tracker",
                                         document.get("tracker")), tries=1))
    return {"refs": tuple(pairs),
            "reads": tuple(one_reads),
            "not_wanted": tuple(document.get("not_wanted") or ()),
            "baseline": document.get("baseline") or {},
            "project_id": document.get("project_id")}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Answer one recorded settings read (CFG-2).")
    parser.add_argument("--input", required=True, metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        document = gate_base.read_json_file(args.input, name="read")
        built = from_document(document)
        report = judge(built["reads"], not_wanted=built["not_wanted"],
                       baseline=built["baseline"],
                       project_id=built["project_id"])
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": str(exc),
                          "counts": exc.counts}, indent=2, sort_keys=True))
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "field": exc.call,
                          "detail": exc.detail}, indent=2, sort_keys=True))
        return 1
    body = report.as_dict()
    if not report.ok:
        first = report.refused[0]
        body["code"] = ifc.POLICY_REFUSED
        body["detail"] = "%s (%s)%s: %s" % (
            first.setting, first.reason,
            (" on " + first.ref) if first.ref else " on the tracker",
            first.detail.get("why", ""))
    print(json.dumps(body, indent=2, sort_keys=True))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
