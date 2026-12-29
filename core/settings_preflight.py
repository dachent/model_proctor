#!/usr/bin/env python3
"""settings_preflight — CFG-2: one setting, one reason, and the dispatch.

One public call answers the dispatch question, and it reads its own baseline:

    report = settings_preflight.refuse_or_run(store, host, tracker, config,
                                              integration=("integration/s2",))

What it reads, from CFG-2 (plan line 185) and the lead's rulings of 2026-12-24:

  * on `main`: no direct push, merge restricted to the owner, and the common set
    (`pr_only`, `required_checks`, `no_force_push`, `no_deletion`,
    `governor_approval`);
  * on each configured `integration/*` ref and each `settings.release_refs` entry
    (a full ref name, or a pattern — passed to the adapter as it stands and named
    as it stands): the common set;
  * on the tracker: `done_statuses` (the names of the done-category statuses, one
    per line, compared as a set) and one `owner_only:<status>` per name, plus
    `transition_automations_off` and `smart_commits_off`.

A mandatory setting that is absent, stated not wanted, unreadable after MRG-4's
retries, drifted since the last accepted read, or readable with its outcome not
shown (`unknown`) refuses the dispatch and names the setting; the five reasons
are separate fields, counted apart (R-S2-3). A rule stated `present` with nothing
or with zero behind it (`required_checks: ""`, `required: 0`) is absent, not
present. A configured ref whose read fails is refused with its state `unknown`.

**The baseline is per project, per ref and per setting** (ruling B1). An entry
changes only by an accepted read of that very ref and setting: a ref that is not
read in a run keeps its entry, so leaving a ref out for one tick cannot reset
what was accepted. Drift is against that entry, and it holds (ruling 3): a
refused run never moves it, so a loosened protection keeps refusing until

  * the setting is back at the baseline value, or
  * a live typed owner grant names that exact value
    (`settings:<ref>:<setting>@<value>`), which covers this run and moves nothing,
    so the refusal returns when the grant ends, or
  * a second typed owner act, an *accept*, names that exact value
    (`settings.accept:<ref>:<setting>@<value>`): the new value becomes the
    baseline — for a loosening or a tightening, because the program does not know
    which is which.

The first read of a project has no entry: it is accepted only when every
mandatory setting is present as wanted. An entry that cannot be read is refused,
never taken as a first read.

**Reads happen outside every transaction, and the record is one short unit**
(ruling B4): the settings are read with no lock held, then one unit compares the
baseline event it started from with the one in the store (a move is
`stale_revision`) and records the verdict. Nothing holds the store while a
platform is slow.

Four optional settings (CFG-2's own list) are reported, never enforced: the
project may state one as not wanted, and the report carries that preference
beside the state the platform actually shows — still enforced reads `present`,
never "absent" and never "enforced by the harness" (R22).

Refusal codes are the interface's own: `policy_refused` for the verdict,
`schema_refused` for a config or a read of the wrong shape and for an unreadable
baseline, `stale_revision` for a baseline that moved under the run,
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

# 54: a command run inside a project writes nothing into it — set before the
# first harness module is imported, or the import itself leaves __pycache__.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

import time
from collections.abc import Mapping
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

MAIN = "main"
TRACKER = ""
KINDS = ("main", "integration", "release")
ENTITY = "settings_preflight"

# CFG-2's mandatory settings, by where they live.
MAIN_SETTINGS = ("no_direct_push", "owner_only_merge")
REF_SETTINGS = ("pr_only", "required_checks", "no_force_push", "no_deletion",
                "governor_approval")
DONE_STATUSES = "done_statuses"
OWNER_ONLY = "owner_only:"
TRACKER_SETTINGS = (DONE_STATUSES, "transition_automations_off",
                    "smart_commits_off")

# Settings whose value is a rule's strength: stated present with nothing or with
# zero behind it is a rule with no effect, which is `absent` (ruling B9).
COUNTED = ("required_checks", "required_approvals", "governor_approval")

# CFG-2's optional settings: reported beside the project's preference, never
# enforced. `closure_record_validator` is the tracker's own.
OPTIONAL_SETTINGS = ("head_up_to_date", "native_merge_queue",
                     "integration_ref_creation", "closure_record_validator")
TRACKER_OPTIONAL = ("closure_record_validator",)

# The config's own vocabulary for the tracker's status texts (the lead's ruling
# of 2026-12-24): `tracker.statuses {workable, done, held}`. The platform's
# `done_statuses` must name exactly the config's done statuses.
STATUSES = ("workable", "done", "held")

# The five reasons a mandatory setting can refuse, counted apart (R-S2-3).
REASONS = ("absent", "not_wanted", "unreadable", "drifted", "unknown")

# MRG-4: a read that fails is tried 3 times within a minute.
MAX_TRIES = 3
DEFAULT_WAIT = 20.0
#: MRG-4 R24's "within a minute" as a wall clock over **one reading** (its tries
#: and its waits together). The retries alone say nothing about a host that does
#: not answer: the shipped transport gives every exchange
#: `gov/http_transport.py`'s `DEFAULT_TIMEOUT_S` (30 s) of its own, so three
#: tries on a dead host cost 3 x 30 s = 90 s per governed read, and a project
#: with an integration branch and a release ref reads main, integration, release
#: and the tracker -- 4 x 90 s = 6 minutes in one tick, against the tick's own
#: cadence of 30 s (`gov/__init__.py`) and a stale-tick alarm at 900 s. So a
#: reading ends at this deadline whatever the host does, what was not read is
#: UNKNOWN, and the code host is not asked for its other refs in that tick.
#: The deadline bounds the tries **started**: a call already sent is not
#: interruptible, so a reading against a 30 s transport costs this much **plus
#: the exchange in flight** -- 60 s + 30 s = 90 s at worst, which is what the
#: tick measurement in `gov/wiring.py` shows.
READING_DEADLINE_S = 60.0

# The one reason a typed grant may cover (MRG-4's drift exception).
GRANTABLE = ("drifted",)

# How an owner grant names the value it covers: one scope per exact value.
COVER = "settings"
ACCEPT = "settings.accept"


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
    """Every mandatory tracker setting: the three own ones, then one per status."""
    names = list(TRACKER_SETTINGS)
    view = observed.get(DONE_STATUSES)
    if view is not None and view.state == "present":
        names.extend(OWNER_ONLY + status for status in done_statuses(view.value))
    return tuple(names)


def normalised_value(setting, value):
    """The value as it is compared: `done_statuses` as a set of names, else text."""
    if setting == DONE_STATUSES:
        return "\n".join(sorted(set(done_statuses(value))))
    return value if isinstance(value, str) else ""


def value_digest(setting, value):
    """The one function that names a value in a grant's scope (D2).

    A digest, not the value: the register refuses a scope with a control
    character, a non-ASCII character or a double blank, and a status list or a
    non-ASCII status name would then have no grant an owner could record at all.
    Sixteen hex digits of the sha-256 of the normalised value, and the refusal
    prints the exact scope to copy.
    """
    text = normalised_value(setting, value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def scope_of(kind, ref, setting, value):
    """The exact scope text an owner grants: a cover, or an accept (D2)."""
    return "%s:%s:%s@%s" % (kind, ref or "tracker", setting,
                            value_digest(setting, value))


def scopes_for(why):
    """The cover and the accept scope for one refusal, ready to copy."""
    return {"cover_scope": scope_of(COVER, why.ref, why.setting, why.value),
            "accept_scope": scope_of(ACCEPT, why.ref, why.setting, why.value)}


def no_effect(setting, value):
    """A counted rule stated present with no text behind it has no effect.

    Only empty text is judged here (D9): `absent` is the adapter's own word for a
    rule a platform says has nothing behind it, and guessing at free text ("0",
    "none", "[]") showed more ways to be wrong than right. So a rule that says
    `present` with `""` is refused as `absent`, and every other text is read as
    the platform's answer, whatever it says.
    """
    if setting not in COUNTED:
        return False
    return not isinstance(value, str) or not value.strip()


@dataclass(frozen=True)
class Read:
    """What one read answered: the settings, or the code that stopped it."""
    kind: str
    ref: str
    settings: tuple = ()
    error: str = ""
    detail: str = ""
    tries: int = 0
    #: the deadline, not the host, ended the tries (MRG-4 R24): the others of
    #: that host are not read again in this tick
    timed_out: bool = False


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
    """A refusal a live typed owner act settled: a cover, or an acceptance."""
    setting: str
    ref: str
    kind_of_grant: str
    grant_id: str
    value: object = None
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
    baseline: dict = field(default_factory=dict)      # ref -> {name: [state, value]}
    tries: dict = field(default_factory=dict)         # ref -> attempts
    refs: tuple = ()                                  # ((kind, ref), ...)
    recorded: str = ""                                # the event id, when written
    baseline_of_run: dict = field(default_factory=dict)   # what the run read first
    grants_of_run: object = None                      # the register it asked

    def as_dict(self):
        return {"schema": SCHEMA, "project_id": self.project_id,
                "ok": self.ok,
                "refused": [{"setting": one.setting, "reason": one.reason,
                             "ref": one.ref, "kind": one.kind,
                             "state": one.state, "value": one.value,
                             "detail": dict(one.detail)}
                            for one in self.refused],
                "granted": [{"setting": one.setting, "ref": one.ref,
                             "grant": one.kind_of_grant,
                             "grant_id": one.grant_id,
                             "value": one.value, "expires_at": one.expires_at}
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
                "refs": [[kind, ref] for kind, ref in self.refs],
                "recorded": self.recorded}

    def __repr__(self):
        return ("Report(ok=%r, refused=%r, granted=%r, optional=%r)"
                % (self.ok, [(one.setting, one.reason, one.ref)
                             for one in self.refused],
                   [(one.setting, one.kind_of_grant) for one in self.granted],
                   [(one.setting, one.preference, one.state)
                    for one in self.optional]))


def _plain(rows):
    return {ref: {name: list(pair) for name, pair in entries.items()}
            for ref, entries in rows.items()}


# -- the refs -----------------------------------------------------------------

def governed_refs(config, *, integration=()):
    """`main`, then the integration refs, then `settings.release_refs`.

    One entry per ref: a ref named twice is read once (ruling B6). Patterns are
    passed through as they are written: the adapter answers for a pattern, and
    the refusal names the pattern (ruling B5).
    """
    code = (config or {}).get("code") or {}
    main = code.get("default_branch") or MAIN
    ordered = [("main", _text("governed_refs", "main", main))]
    for ref in _refs("integration", integration):
        ordered.append(("integration", ref))
    settings = (config or {}).get("settings")
    if not isinstance(settings, Mapping):   # a validated config is read-only
        _refuse("governed_refs", ifc.SCHEMA_REFUSED,
                "settings.release_refs is required: the refs the project "
                "releases from, as a list (empty when it has none)")
    release = settings.get("release_refs")
    if not isinstance(release, (list, tuple)):
        _refuse("governed_refs", ifc.SCHEMA_REFUSED,
                "settings.release_refs is a list of ref names or patterns, "
                "empty when the project has none")
    for ref in _refs("release", release):
        ordered.append(("release", ref))
    seen, unique = set(), []
    for kind, ref in ordered:
        if ref in seen:
            continue
        seen.add(ref)
        unique.append((kind, ref))
    return tuple(unique)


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
        if one.value is not None and not isinstance(one.value, str):
            # a value is the platform's own words or null: anything else is a
            # read nobody can use, and the whole ref goes unreadable (D6)
            _refuse("reads", ifc.SCHEMA_REFUSED,
                    "%s states %r with a value of type %s, not text or null"
                    % (name, one.name, type(one.value).__name__))
        if one.name in seen:
            _refuse("reads", ifc.SCHEMA_REFUSED,
                    "%s states %r twice" % (name, one.name))
        seen.add(one.name)
        out.append(one)
    return tuple(out)


def reads(host, tracker, refs, *, tries=MAX_TRIES, wait=DEFAULT_WAIT,
          sleep=None, now=None, deadline=None):
    """Read every governed ref and the tracker, MRG-4's retries included.

    `deadline` bounds one reading -- its tries and its waits -- in wall clock
    seconds (`READING_DEADLINE_S`). A reading the deadline ended is UNKNOWN, and
    the code host's remaining refs are not tried again in this tick: a host that
    did not answer once is not asked four more times at 30 s an exchange. The
    tracker is another host and is still read.
    """
    _whole("reads", "tries", tries)
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or wait < 0:
        _refuse("reads", ifc.ARGUMENT_MISSING, "wait is a number of seconds")
    if float(wait) * (tries - 1) >= 60:
        _refuse("reads", ifc.ARGUMENT_MISSING,
                "MRG-4's retries fit inside a minute: tries=%d and wait=%r do "
                "not" % (tries, wait))
    if deadline is None:
        deadline = READING_DEADLINE_S
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) \
            or deadline <= 0:
        _refuse("reads", ifc.ARGUMENT_MISSING,
                "deadline is a positive number of seconds")
    sleep = sleep or time.sleep
    now = now or time.monotonic
    out = []
    spent = None
    for kind, ref in refs:
        if spent is not None:
            out.append(Read(kind, ref, error=ifc.ADAPTER_UNKNOWN, timed_out=True,
                            detail="not tried in this tick: the code host did "
                                   "not answer %r within %gs (MRG-4 R24)"
                                   % (spent, deadline)))
            continue
        one = _one_read(kind, ref,
                        lambda: _checked(ref, host.read_settings(ref)),
                        tries=tries, wait=wait, sleep=sleep, now=now,
                        deadline=deadline)
        out.append(one)
        if one.timed_out:
            spent = ref
    out.append(_one_read("tracker", TRACKER,
                         lambda: _checked("the tracker", tracker.read_settings()),
                         tries=tries, wait=wait, sleep=sleep, now=now,
                         deadline=deadline))
    return tuple(out)


def _one_read(kind, ref, call, *, tries, wait, sleep, now=None, deadline=None):
    """One read, tried `tries` times; the first good read wins (MRG-4).

    The tries and their waits share one deadline (`READING_DEADLINE_S` unless
    the caller names one): a host that does not answer cannot hold a tick for
    3 x its transport's own budget. The deadline bounds the tries **started** --
    a call already sent is not interruptible, so the reading costs the deadline
    plus the exchange in flight (30 s with the shipped transport), 90 s at worst.
    """
    now = now or time.monotonic
    if deadline is None:
        deadline = READING_DEADLINE_S
    started = now()
    attempt = 0
    while True:
        attempt += 1
        try:
            return Read(kind, ref, settings=call(), tries=attempt)
        except ifc.InterfaceRefused as exc:
            error, detail = exc.code, exc.detail or ""
        except Exception as exc:                      # noqa: BLE001
            error, detail = ifc.ADAPTER_UNKNOWN, "%s: %s" % (
                type(exc).__name__, exc)
        if attempt >= tries:
            return Read(kind, ref, error=error, detail=detail, tries=attempt)
        left = float(deadline) - (now() - started)
        if left <= 0:
            return Read(
                kind, ref, error=ifc.ADAPTER_UNKNOWN, tries=attempt,
                timed_out=True,
                detail="not read within %gs: the deadline covers all %d tries "
                       "of one reading (MRG-4 R24); last: %s"
                       % (deadline, tries, detail or error))
        if wait:
            sleep(min(float(wait), left))


def _whole(call, name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        _refuse(call, ifc.ARGUMENT_MISSING,
                "%s is a whole number of at least 1" % name)


# -- the verdict ---------------------------------------------------------------

def declared_done(config, validated=None):
    """The config's done statuses, as a set (the lead's ticket ruling).

    `config` is what the caller handed in; S-PLN-B's key may be in the validated
    copy or still only in the raw one, so both are read. Absent is a refusal: the
    comparison this rule makes has nothing to compare with.
    """
    statuses = None
    for source in (validated or {}, config or {}):
        tracker = (source or {}).get("tracker")
        if isinstance(tracker, Mapping) \
                and isinstance(tracker.get("statuses"), Mapping):
            statuses = tracker["statuses"]
            break
    if not isinstance(statuses, Mapping):
        _refuse("declared_done", ifc.SCHEMA_REFUSED,
                "tracker.statuses is required: {workable, done, held}, the "
                "project's own words for the tracker's status texts")
    unknown = sorted(set(statuses) - set(STATUSES))
    if unknown:
        _refuse("declared_done", ifc.SCHEMA_REFUSED,
                "tracker.statuses: unknown key %s" % unknown)
    done = statuses.get("done")
    if not isinstance(done, (list, tuple)) or not done \
            or any(not isinstance(one, str) or not one.strip() for one in done):
        _refuse("declared_done", ifc.SCHEMA_REFUSED,
                "tracker.statuses.done is a list of the tracker's status texts "
                "that mean done")
    return frozenset(one.strip() for one in done)


def judge(one_reads, *, not_wanted=(), baseline=None, grants=None,
          project_id=None, done=None):
    """The verdict over what was read: present-as-wanted, or refusal by name."""
    declared = _declared(not_wanted)
    kept = _baseline(baseline)
    refused, granted = [], []
    accepted_here = set()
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
        if done is not None and one.kind == "tracker":
            view = observed.get((one.ref, DONE_STATUSES))
            if view is not None and view.state == "present":
                platform = frozenset(done_statuses(view.value))
                if platform != done:
                    why = _refusal(
                        DONE_STATUSES, "drifted", one, view,
                        detail={"was": sorted(done),
                                "why": "the platform's done statuses %s are not "
                                       "the config's %s"
                                       % (sorted(platform), sorted(done))})
                    why.detail.update(scopes_for(why))
                    covered = _covered(grants, why)
                    if covered is not None:
                        granted.append(covered)
                        accepted_here.add((why.ref, why.setting))
                        continue
                    refused.append(why)
                    continue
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
    for one in granted:
        if one.kind_of_grant == ACCEPT:
            accepted_here.add((one.ref, one.setting))
    optional = _optional(one_reads, declared, observed)
    verdict = Report(ok=not refused, project_id=project_id or "",
                     refused=tuple(refused), granted=tuple(granted),
                     optional=tuple(optional), counted=counted, read=read,
                     tries=tries, refs=tuple(refs))
    moved = _merge(kept, read, one_reads, accepted_here) if verdict.ok else kept
    verdict = _with_baseline(verdict, moved)
    return verdict


def _with_baseline(verdict, baseline):
    return Report(verdict.ok, verdict.project_id, verdict.refused,
                  verdict.granted, verdict.optional, verdict.counted,
                  verdict.read, baseline, verdict.tries, verdict.refs,
                  verdict.recorded, verdict.baseline_of_run,
                  verdict.grants_of_run)


def _merge(kept, read, one_reads, accepted=()):
    """The baseline moves by exactly two ways (the lead's D1).

    A setting that has **no entry** gets one, in a run that is ok; and an owner's
    *accept* for exactly this setting and value replaces its entry. Nothing else
    moves an entry: a setting already in the baseline is either at its accepted
    value (ok) or drifted (refused), and a covered drift is covered for that run
    alone. A ref or a setting not read this time keeps what it had.
    """
    merged = {ref: {name: list(pair) for name, pair in entries.items()}
              for ref, entries in kept.items()}
    for one in one_reads:
        if one.error:
            continue
        if one.kind == "tracker":
            names = tracker_names({view.name: view for view in one.settings})
        else:
            names = stated_names(one.kind)
        rows = read.get(one.ref) or {}
        for name in names:
            pair = rows.get(name)
            if not pair:
                continue
            present = pair[0] == "present" and not no_effect(name, pair[1])
            if (one.ref, name) in accepted or (
                    present and name not in merged.get(one.ref, {})):
                if present:
                    merged.setdefault(one.ref, {})[name] = list(pair)
    return merged


def _baseline(value):
    """A baseline read back: an object of ref -> setting -> [state, value].

    An entry that cannot be read is refused, never taken as "no baseline"
    (ruling B3): a first read is only a ledger with no entry at all.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        _refuse("judge", ifc.SCHEMA_REFUSED,
                "the baseline is an object of ref -> setting -> [state, value]")
    out = {}
    for ref, rows in value.items():
        if not isinstance(ref, str) or not isinstance(rows, dict):
            _refuse("judge", ifc.SCHEMA_REFUSED,
                    "the baseline is an object of ref -> setting -> "
                    "[state, value]")
        out[ref] = {}
        for name, pair in rows.items():
            if not isinstance(name, str) or not isinstance(pair, (list, tuple)) \
                    or len(pair) != 2 or pair[0] not in ifc.SETTING_STATES:
                _refuse("judge", ifc.SCHEMA_REFUSED,
                        "the baseline entry for %r is [state, value]" % (name,))
            out[ref][name] = [pair[0], pair[1]]
    return out


def known_settings():
    """Every setting name this preflight reads or reports.

    One source for the vocabulary a project's `settings.not_wanted` list may
    name (CFG-2 / S3-O67): the mandatory settings of both kinds and the optional
    ones; `owner_only:` names are matched by prefix.
    """
    return frozenset(stated_names("main") + TRACKER_SETTINGS
                     + OPTIONAL_SETTINGS)


def _declared(not_wanted):
    """The project's stated preferences, as {name: 'not wanted'}."""
    if not_wanted is None:
        return {}
    if isinstance(not_wanted, str):
        not_wanted = (not_wanted,)
    if isinstance(not_wanted, dict) or not hasattr(not_wanted, "__iter__"):
        _refuse("judge", ifc.ARGUMENT_MISSING,
                "not_wanted is a list of setting names the project states as "
                "not wanted")
    known = known_settings()
    out = {}
    for name in list(not_wanted):
        _text("judge", "not_wanted", name)
        if name not in known and not name.startswith(OWNER_ONLY):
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
    if no_effect(name, view.value):
        return _refusal(name, "absent", one, view,
                        detail={"why": "stated present with nothing or zero "
                                       "behind it, so the rule has no effect"})
    if name == DONE_STATUSES and not done_statuses(view.value):
        return _refusal(name, "absent", one, view,
                        detail={"why": "states no done-category status, so no "
                                       "transition is restricted"})
    was = (baseline.get(one.ref) or {}).get(name)
    if isinstance(was, (list, tuple)) and len(was) == 2 and was[0] == "present" \
            and normalised_value(name, was[1]) \
            != normalised_value(name, view.value):
        refusal = _refusal(name, "drifted", one, view,
                           detail={"was": was[1],
                                   "why": "changed since the last accepted read "
                                          "(MRG-4): the last accepted value is "
                                          "the baseline until it returns, a "
                                          "grant covers this value, or an "
                                          "accept makes it the baseline"})
        refusal.detail.update(scopes_for(refusal))
        return refusal
    return None


def _covered(grants, why):
    """A live typed owner act for this exact value: a cover, or an accept."""
    if grants is None:
        return None
    for kind_of_grant in (ACCEPT, COVER):
        scope = scope_of(kind_of_grant, why.ref, why.setting, why.value)
        try:
            grant = grants.require_grant(scope)
        except ifc.InterfaceRefused:
            continue
        except Exception:                             # noqa: BLE001
            # a register that cannot answer covers nothing
            return None
        if grant is None:
            continue
        return Granted(why.setting, why.ref, kind_of_grant,
                       getattr(grant, "grant_id", ""), why.value,
                       getattr(grant, "expires_at", None))
    return None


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


# -- the baseline event --------------------------------------------------------

def baseline_of(store, project_id, grants=None):
    """The baseline to judge against, the last event's id, and how it was found.

    `state` is one of:

      * `first` — the ledger holds no event of this kind for the project (B3/D4);
      * `readable` — the last entry's baseline was read;
      * `freed` — the last entry cannot be read and an owner's accept for
        `baseline:<event id>` freed it; the baseline is then the **newest readable
        baseline before it**, so a drift that happened meanwhile is still refused
        (E1);
      * `freed-nothing` — the entry was freed and there is no readable baseline
        before it: the caller lists the settings now in force and the owner must
        accept that list's digest.
    """
    _text("baseline_of", "project_id", project_id)
    try:
        rows = store.events(ENTITY, project_id)
    except ifc.InterfaceRefused:
        raise
    except Exception as exc:                          # noqa: BLE001
        _refuse("baseline_of", ifc.SCHEMA_REFUSED,
                "the baseline cannot be read (%s): a store that will not answer "
                "is not a first read" % type(exc).__name__)
    if not rows:
        return {}, "", "first"
    last = rows[-1]
    kept = _readable_baseline(last)
    if kept is not None:
        return kept, last.event_id, "readable"
    if not _baseline_accepted(grants, last.event_id):
        _refuse("baseline_of", ifc.SCHEMA_REFUSED,
                "the last verdict (%s) carries no baseline a reader can use: an "
                "entry that cannot be read is not a first read. An owner's "
                "accept for the scope %r frees it"
                % (last.event_id, "baseline:" + last.event_id))
    for older in reversed(rows[:-1]):
        kept = _readable_baseline(older)
        if kept is not None:
            # the entry is freed, and the drift since this baseline still counts
            return kept, last.event_id, "freed"
    return {}, last.event_id, "freed-nothing"


def _readable_baseline(event):
    """One event's baseline, or None when the entry cannot be read."""
    payload = getattr(event, "payload", None)
    if not isinstance(payload, dict) or not isinstance(payload.get("baseline"),
                                                      dict):
        return None
    try:
        return _baseline(payload["baseline"])
    except ifc.InterfaceRefused:
        return None


def _scope_taken(grants, scope):
    """Is there a live owner act for this exact scope?"""
    if grants is None:
        return False
    try:
        return grants.require_grant(scope) is not None
    except ifc.InterfaceRefused:
        return False
    except Exception:                                 # noqa: BLE001
        return False


def reported_refs(one_reads):
    """The refs a report would name, without reading anything again."""
    return tuple((one.kind, one.ref) for one in one_reads)


def _baseline_accepted(grants, event_id):
    """Is there an owner accept for `baseline:<event id>`? (D4)"""
    if grants is None or not event_id:
        return False
    try:
        return grants.require_grant("baseline:" + event_id) is not None
    except ifc.InterfaceRefused:
        return False
    except Exception:                                 # noqa: BLE001
        return False


def in_force(read):
    """The settings now in force, as one canonical text and its digest (E1).

    The owner reads the list and accepts its digest: with no readable baseline
    before it, nothing else can say what the project's settings are.
    """
    text = json.dumps(_plain(read), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)
    return text, value_digest("in force", text)


def record(store, report, *, at, request_id=""):
    """One unit: the baseline is re-compared, then the verdict is written.

    The settings were read with no lock held; this unit holds the store only for
    the compare and the append (ruling B4). A baseline event that moved since the
    read is `stale_revision`: the run judged settings against a baseline the
    store no longer holds.
    """
    _text("record", "at", at)
    conn = store.connection()
    with store.unit(conn):
        current, last_id, _found = baseline_of(store, report.project_id,
                                               report.grants_of_run)
        if _plain(current) != _plain(report.baseline_of_run):
            _refuse("record", ifc.STALE_REVISION,
                    "the baseline moved while the settings were read (%s): this "
                    "run judged against another one" % report.project_id)
        event_id = _event_id(report, at, request_id, last_id)
        payload = report.as_dict()
        payload["event_id"] = event_id
        event = ifc.Event(event_id=event_id, kind="decision", entity_type=ENTITY,
                          entity_id=report.project_id, at=at, actor="governor",
                          actor_role="governor", payload=payload)
        store.append(conn, event, store.current_revision(conn, ENTITY,
                                                          report.project_id))
    return event_id


def _event_id(report, at, request_id, last_id=""):
    seed = "%s:%s:%s:%s:%s" % (report.project_id, at, request_id, last_id,
                               json.dumps(report.as_dict().get("read"),
                                          sort_keys=True))
    return "settings-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


# -- the one public call -------------------------------------------------------

def refuse_or_run(store, host, tracker, config, *, integration=(),
                  not_wanted=(), grants=None, tries=MAX_TRIES,
                  wait=DEFAULT_WAIT, sleep=None, clock=None, now=None,
                  deadline=None):
    """Read the settings outside any lock, judge against the stored baseline, and
    record one verdict — or refuse, naming the setting.

    `store` is the ledger (the one writer); there is no baseline argument: the
    baseline is read from the store, and a first read is only a store with no
    entry for the project (ruling B3).
    """
    if not isinstance(config, dict):
        _refuse("refuse_or_run", ifc.ARGUMENT_MISSING,
                "the project config is required")
    validated = project_config.validate(config)
    project = validated["project_id"]
    done = declared_done(validated)
    kept, event_id, found = baseline_of(store, project, grants)
    refs = governed_refs(validated, integration=integration)
    one_reads = reads(host, tracker, refs, tries=tries, wait=wait, sleep=sleep,
                      now=now, deadline=deadline)
    if found == "freed-nothing":
        # no readable baseline before the freed entry: the settings in force are
        # listed, and the owner's accept must name that list's digest (E1)
        current = _plain({one.ref: {view.name: [view.state, view.value]
                                    for view in one.settings}
                          for one in one_reads if not one.error})
        text, digest = in_force(current)
        scope = "baseline:" + digest
        if not _scope_taken(grants, scope):
            why = Refusal(
                "in force", "unreadable", "", "project", state="unreadable",
                detail={"why": "no readable baseline stands before the freed "
                               "entry (%s) and the settings now in force are not "
                               "accepted" % event_id,
                        "in_force": current, "in_force_text": text,
                        "accept_scope": scope})
            blocked = _carried(
                Report(False, project, (why,), (), (), {"unreadable": 1},
                       {}, {}, {}, reported_refs(one_reads)), kept, grants)
            refusal = ifc.InterfaceRefused(
                INTERFACE, "refuse_or_run", ifc.POLICY_REFUSED,
                "no readable baseline stands before the freed entry (%s); the "
                "settings now in force are %s. An owner's accept for the scope "
                "%r makes them the baseline"
                % (event_id, json.dumps(current, sort_keys=True), scope))
            refusal.report = blocked
            raise refusal
    report = judge(one_reads, not_wanted=not_wanted, baseline=kept,
                   grants=grants, project_id=project, done=done)
    report = _carried(report, kept, grants)
    at = _utc(clock)
    written = record(store, report, at=at,
                     request_id="settings-" + project)
    report = _recorded(report, written)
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


def _carried(report, kept, grants=None):
    return Report(report.ok, report.project_id, report.refused, report.granted,
                  report.optional, report.counted, report.read, report.baseline,
                  report.tries, report.refs, report.recorded, kept, grants)


def _recorded(report, event_id):
    return Report(report.ok, report.project_id, report.refused, report.granted,
                  report.optional, report.counted, report.read, report.baseline,
                  report.tries, report.refs, event_id, report.baseline_of_run,
                  report.grants_of_run)


def _utc(clock):
    """The reading's stamp, in the one form the cadence can read back.

    `gov/wiring.py`'s `_settings_due` computes the reading's age with
    `host_log.parse_time`, which reads an ISO stamp **with its offset** and not a
    naive one: a stamp of the form `...T13:57:49` came back as None, so every
    reading looked like "its time cannot be read", was always due, and the
    once-a-minute retry (MRG-4 R24) never engaged. The offset is what makes the
    age computable.
    """
    import datetime
    moment = clock() if callable(clock) else None
    if moment is None:
        moment = datetime.datetime.now(datetime.timezone.utc).timestamp()
    return datetime.datetime.fromtimestamp(
        float(moment), datetime.timezone.utc).isoformat(timespec="seconds")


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
    project = _text("from_document", "project_id", document.get("project_id"))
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
    declared = document.get("not_wanted", [])
    if not isinstance(declared, list):
        _refuse("from_document", ifc.SCHEMA_REFUSED,
                "not_wanted is a list of setting names")
    kept = document.get("baseline")
    if kept is not None and not isinstance(kept, dict):
        _refuse("from_document", ifc.SCHEMA_REFUSED,
                "baseline is an object of ref -> setting -> [state, value]")
    return {"refs": tuple(pairs),
            "reads": tuple(one_reads),
            "not_wanted": tuple(declared),
            "baseline": kept or {},
            "project_id": project}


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
