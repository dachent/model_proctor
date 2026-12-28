"""MRG-4: the settings read, the drift page, the budget, and the revokes.

Four duties, each with its own clock:

  * **read** the branch restrictions every 10 minutes and when a webhook says a
    rule may have changed. A webhook is an argument to a function here; no
    listener is built.
  * **retry** a failed read three times inside a minute and then once a minute, so
    dispatch comes back with the first good read after an outage. A failed read
    does not move the ten-minute schedule, and the state that decides when the
    next try is due survives a governor restart (`snapshot` / `restore`).
  * **compare** against what the project was **onboarded with** — state and value:
    a count that fell from 2 to 0 is `setting_changed`, a rule that went away is
    `setting_absent`, one that appeared is `setting_drifted`, and a ref nobody
    onboarded is `setting_unonboarded` rather than silently clean.
  * **page** once per drift: the condition is opened by the key the governor's own
    `pages` module owns (`posted` answers whether it is open).

The two revoke classes ride on the same call and are two reasons, never one: a
grant that expired takes with it every approval that relied on it
(`grant_expired`), and a `main` that moved revokes the approval on a PR whose head
no longer contains it (`base_moved`). A revoke handed in is done at the next call
whether or not a read is due — it waits for no settings read.
"""
import json
import os
import re
import sys
import time
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Drift"
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-mrg-4-restriction-drift",)
#: MRG-4: every 10 minutes and on webhook, not every tick (the rate budget).
INTERVAL_S = 600
#: R24: a failed read is tried three times within a minute, then once a minute.
FAIL_TRIES = 3
FAIL_WINDOW_S = 60
RETRY_S = 60
#: The cadence a request count is multiplied to (the governor's tick).
TICK_S = 30
#: The platform's own hourly limit for one user (Bitbucket's documented base).
HOURLY_LIMIT = 1000
SETTING_STATES = ("present", "absent", "unknown")


class Drift(NamedTuple):
    """One call's answer: the settings, the reasons, and what to withdraw."""

    at: str = ""
    refs: tuple = ()
    reasons: tuple = ()
    pages: tuple = ()
    revokes: tuple = ()
    reads: int = 0
    rate_limited: int = 0
    next_at: float = 0.0
    optional: tuple = ()

    @property
    def codes(self):
        return [one.code for one in self.reasons]

    def as_dict(self):
        return {"at": self.at, "refs": list(self.refs),
                "reasons": [one.as_dict() for one in self.reasons],
                "pages": [one.as_dict() for one in self.pages],
                "revokes": [one.as_dict() for one in self.revokes],
                "optional": [one.as_dict() for one in self.optional],
                "reads": self.reads, "rate_limited": self.rate_limited,
                "next_at": self.next_at}


def page_key(reason, episode=None):
    """The key a page condition is opened under: one per code, ref and detail.

    K1: an optional episode joins it. A drift that was cured and comes back is
    another episode, so its key is new and the tracker's own look-up no longer
    answers with the first page for ever; the first episode keeps the old key.
    """
    import hashlib
    digest = hashlib.sha256(("%s|%s|%s" % (reason.code, reason.subject,
                                           reason.detail)).encode("utf-8"))
    base = "bvh:page:bar:%s:%s" % (reason.code, digest.hexdigest()[:16])
    if episode in (None, 1, "1"):
        return base
    return "%s:%s" % (base, episode)


def _stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def state_of(settings, name, default="unknown"):
    for one in settings or ():
        if one.name == name:
            return one.state
    return default


#: The words a platform uses for a rule it has switched off. A value naming one
#: of them states a count of zero; nothing else without a number is a zero.
OFF_WORDS = ("disabled", "not required", "not_required", "off", "none",
             "no checks", "no approvals")


def stated_count(value):
    """The number a setting states, or None when this module cannot read it.

    The adapters state `"required: 2"`, `"strict: True; required: 1"`, and a bare
    count; a plugin may add its own words after the number (`"required: 0
    (rule 1)"`). So the count is the number that follows `required:`, or the
    whole value when it is one number — never every digit glued together, which
    read `"(rule 1)"` as a one and "01" as eleven. A word a platform uses for a
    switched-off rule is zero. Anything else is **None**, which a caller must
    treat as unknown and never as fine (CTL-1 R11, reviewer's row 3).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    match = re.search(r"required\s*[:=]\s*(\d+)", text)
    if match is not None:
        return int(match.group(1))
    match = re.search(r"\b(\d+)\s+required\b", text)
    if match is not None:
        return int(match.group(1))            # "0 required": the number first
    if re.fullmatch(r"\d+", text):
        return int(text)
    if text in OFF_WORDS:
        return 0
    return None


#: The settings whose value is a count (r34): the adapter's own vocabulary
#: (`bar/hosts.py` read_settings) -- `required_approvals` states
#: `required: <n>`, `required_checks` states `strict: <b>; required: <n>`. For
#: these a present value must state a positive count, so an unreadable or
#: zero-effect value (`required: None`, `0 required`, `disabled`, `bypass
#: enabled`) is never clean, whatever the project onboarded. No count = refused.
COUNT_SETTINGS = ("required_approvals", "required_checks")


def _wanted(wanted):
    """(state, value) from what a project was onboarded with."""
    if isinstance(wanted, dict):
        return wanted.get("state"), wanted.get("value")
    if isinstance(wanted, (list, tuple)):
        state = wanted[0] if wanted else None
        value = wanted[1] if len(wanted) > 1 else None
        return state, value
    if isinstance(wanted, str) and wanted in SETTING_STATES:
        return wanted, None
    return None, wanted


def with_expected(refs, expected):
    """The refs to read: the caller's, plus every ref the project onboarded.

    MRG-4 (reviewer's row 3, second half): a caller's list that omits an
    onboarded ref is exactly how a drifted branch went unread, so the two edges
    that assemble the list — the drift CLI's settings file and the governor's
    bar config — add every onboarded ref here, and a ref added this way is read
    like the others (a read that states nothing for it is `setting_absent` per
    onboarded setting). Compared by `refs.normalise`, so `main` and
    `refs/heads/main` are one entry; a spelling normalise refuses is kept as it
    was handed in, and its read refuses it by name.
    """
    out = list(refs or ())
    seen = set()
    for one in out:
        seen.add(_same_key(one))
    for name in sorted(expected or {}):
        key = _same_key(name)
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return tuple(out)


def _same_key(ref):
    try:
        import refs as refs_module
        return refs_module.normalise(ref, "with_expected")
    except Exception:                          # noqa: BLE001 - unreadable, as text
        return str(ref)


class Reader:
    """The schedule and the count: when a read runs, and what it cost.

    `read(ref)` answers a list of `SettingView` or raises `RateLimited` /
    `InterfaceRefused`. `page(reason, key)` delivers a page (the governor passes
    its own `pages.page`); `posted(key)` answers whether a page condition is open,
    so a drift that stays is paged once.

    `expected` is what the project was onboarded with: per ref, per setting name,
    a value to compare (`"required: 2"`), a state (`"present"`), or a pair
    `("present", "required: 2")`.
    """

    def __init__(self, *, read, page=None, posted=None, expected=None,
                 clock=None, sleep=None, episode=None):
        if not callable(read):
            raise refusal.BarRefused("start", ifc.ARGUMENT_MISSING,
                                     "the reader needs a read function")
        self._read = read
        self._page = page
        self._posted = posted or (lambda key: False)
        self._expected = dict(expected or {})
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        #: `episode(code)` names the occurrence a page belongs to (K1); absent
        #: keeps the old key for the first occurrence and no numbering at all.
        self._episode = episode
        self.last_read = None
        self.next_at = 0.0
        self.failures = {}                 # ref -> (attempts, first_at, next_at)
        self.pending_revokes = []
        self.requests = 0
        self.rate_limited = 0
        self.first_at = None
        self.elapsed = 0.0

    # -- the schedule -------------------------------------------------------
    def due(self, now=None):
        now = self._clock() if now is None else float(now)
        if now < self.next_at:
            return False
        if self.last_read is None:
            return True
        return (now - self.last_read) >= INTERVAL_S

    def per_hour(self, elapsed_s=None):
        """The read rate multiplied to one hour, from the window it was counted in."""
        window = self.elapsed if elapsed_s is None else float(elapsed_s)
        if window <= 0:
            return float(self.requests)
        return self.requests * (3600.0 / window)

    def budget(self, elapsed_s=None):
        """The counted hour and whether it stays inside the platform's limit."""
        hour = self.per_hour(elapsed_s)
        return {"requests": self.requests, "per_hour": hour,
                "limit": HOURLY_LIMIT, "inside": hour <= HOURLY_LIMIT}

    # -- what survives a restart -------------------------------------------
    def snapshot(self):
        """The state a governor restart must keep: the schedule and the failures."""
        return {"last_read": self.last_read, "next_at": self.next_at,
                "failures": dict(self.failures),
                "pending_revokes": list(self.pending_revokes),
                "requests": self.requests, "rate_limited": self.rate_limited,
                "first_at": self.first_at, "elapsed": self.elapsed}

    def restore(self, body):
        """Take a snapshot back; a wrong shape is a refusal, not a reset."""
        if not isinstance(body, dict):
            raise refusal.BarRefused("restore", ifc.REQUEST_INVALID,
                                     "the snapshot is not an object")
        self.last_read = body.get("last_read")
        self.next_at = float(body.get("next_at") or 0.0)
        failures = body.get("failures") or {}
        self.failures = dict(failures) if isinstance(failures, dict) else {}
        self.pending_revokes = [tuple(one) for one in
                                body.get("pending_revokes") or ()]
        self.requests = int(body.get("requests") or 0)
        self.rate_limited = int(body.get("rate_limited") or 0)
        self.first_at = body.get("first_at")
        self.elapsed = float(body.get("elapsed") or 0.0)
        return self

    def save(self, path):
        folder = os.path.dirname(os.path.abspath(str(path)))
        if folder and not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(self.snapshot(), sort_keys=True))
        return path

    @classmethod
    def load(cls, path, **kwargs):
        try:
            with open(path, encoding="utf-8-sig") as handle:
                body = json.load(handle)
        except (OSError, ValueError):
            body = None
        reader = cls(**kwargs)
        if body is not None:
            reader.restore(body)
        return reader

    # -- one call -----------------------------------------------------------
    def tags(self, names, recorded):
        """A tag no harness record made is one reason, paged once like a drift.

        The harness makes the tags it needs (a release, an anchor); a tag it did
        not record is someone's, and the bar names it rather than passing.
        """
        recorded = set(str(one) for one in (recorded or ()))
        out = []
        for name in names or ():
            text = str(name).strip()
            if text and text not in recorded:
                out.append(refusal.make("tag_unrecorded", text,
                                        "no harness record made this tag"))
        return tuple(out)

    def tick(self, now=None, webhook=None, refs=(), revokes=(), expiring=(),
             tags=(), recorded_tags=()):
        """One call: the handed-in revokes, then a read when one is due."""
        now = self._clock() if now is None else float(now)
        refs = tuple(refs or ())
        self.pending_revokes.extend(list(revokes or ()))
        self.pending_revokes.extend(list(expiring or ()))
        reasons, pages, order, optional = [], [], [], []
        reads, limited = 0, 0
        forced = webhook is not None
        tag_reasons = self.tags(tags, recorded_tags)
        reasons.extend(tag_reasons)
        order.extend(tag_reasons)
        if forced or self.due(now):
            for ref in refs:
                settings, why, attempts, limited_here = self._read_ref(ref, now)
                reads += attempts
                limited += limited_here
                if settings is None:
                    reasons.append(why)
                    order.append(why)
                    continue
                for one in self._compare(ref, settings):
                    if one.code == "setting_optional":
                        optional.append(one)
                        continue
                    reasons.append(one)
                    order.append(one)
            self.requests += reads
            self.rate_limited += limited
            if self.first_at is None:
                self.first_at = now
            self.elapsed = max(0.0, now - self.first_at)
        for one in order:
            key = page_key(one, self._episode(one.code) if self._episode is not None
                           else None)
            if self._posted(key):
                continue
            if self._page is not None:
                self._page(one, key)
            pages.append(one)
        out = []
        for pr, key, reason in self.pending_revokes:
            out.append(refusal.make(reason or "base_moved", str(pr), str(key)))
        self.pending_revokes = []
        next_at = (self.last_read or now) + INTERVAL_S
        if next_at < self.next_at:
            next_at = self.next_at
        return Drift(_stamp(now), refs, tuple(reasons), tuple(pages), out,
                     reads, limited, next_at, tuple(optional))

    def _read_ref(self, ref, now):
        """A read with MRG-4's retry: three inside a minute, then once a minute."""
        import hosts
        state = self.failures.get(ref) or {"attempts": 0, "first": now,
                                           "next": now}
        if state["attempts"] and now < state["next"]:
            return None, refusal.make("setting_unknown", ref,
                                      "waiting for the next retry"), 0, 0
        attempts, limited = 0, 0
        last = None
        while attempts < FAIL_TRIES:
            attempts += 1
            try:
                settings = self._read(ref)
                self.failures.pop(ref, None)
                self.last_read = now
                self.next_at = now
                return list(settings or ()), None, attempts, limited
            except hosts.RateLimited as exc:
                limited += 1
                wait = RETRY_S
                try:
                    wait = min(RETRY_S, max(1, int(float(exc.retry_after or 0))))
                except (TypeError, ValueError):
                    wait = RETRY_S
                last = refusal.make("rate_limited", ref,
                                    "429; retried after %ss" % wait)
                state = {"attempts": attempts, "first": state["first"],
                         "next": now + wait}
                self.failures[ref] = state
                if attempts >= FAIL_TRIES or wait >= RETRY_S:
                    break
                self._sleep(wait)
                continue
            except ifc.InterfaceRefused as exc:
                last = refusal.make("setting_unknown", ref,
                                    "the read answered %s" % exc.code)
                state = {"attempts": attempts, "first": state["first"],
                         "next": now + RETRY_S}
                self.failures[ref] = state
                if now - state["first"] >= FAIL_WINDOW_S:
                    break
        # a failed read does not move the ten-minute schedule: the next one is a
        # minute away, and that state is part of the snapshot
        self.failures[ref] = {"attempts": attempts, "first": state["first"],
                              "next": now + RETRY_S}
        self.next_at = max(self.next_at, now + RETRY_S)
        return None, last or refusal.make("setting_unknown", ref,
                                          "the read failed"), attempts, limited

    def _compare(self, ref, settings):
        """The ref as it reads now against what the project was onboarded with."""
        out = []
        expected = self._expected.get(ref)
        stated = dict((one.name, one) for one in settings or ())
        if expected is None:
            out.append(refusal.make("setting_unonboarded", ref,
                                    "this ref was never onboarded, so nothing "
                                    "here can be called drift or clean"))
            for one in settings or ():
                if one.state == "unknown":
                    out.append(refusal.make("setting_unknown",
                                            "%s %s" % (ref, one.name),
                                            "the setting could not be read"))
            return out
        for name, wanted in expected.items():
            if wanted == 'not_wanted':
                continue
            one = stated.get(name)
            state = one.state if one is not None else "absent"
            value = getattr(one, "value", None) if one is not None else None
            if state == "unknown":
                out.append(refusal.make("setting_unknown",
                                        "%s %s" % (ref, name),
                                        "the setting could not be read"))
                continue
            want_state, want_value = _wanted(wanted)
            if want_state and want_state != state:
                code = "setting_absent" if state == "absent" else "setting_drifted"
                out.append(refusal.make(code, "%s %s" % (ref, name),
                                        "onboarded %r, now %r"
                                        % (want_state, state)))
                continue
            if state == "present" and want_state == "present":
                # CTL-1 R11: the count the value states, never the digits glued
                # together; where the project onboarded a count, a value this
                # module cannot read as one is unknown, and an unknown is never
                # clean. The count is read **first** and the rest of the value is
                # compared as it was: `strict: True; required: 1` becoming
                # `strict: False; required: 1` is a change of the rule, though
                # the count is the same.
                count = stated_count(value)
                wanted_count = stated_count(want_value)
                if name in COUNT_SETTINGS and count is None:
                    # r34: a count setting that states no count is UNKNOWN, never
                    # clean -- "required: None", "disabled (bypass enabled)" and
                    # every other value outside the adapter's vocabulary
                    out.append(refusal.make(
                        "setting_unknown", "%s %s" % (ref, name),
                        "states present and its value states no count: %r -- a "
                        "count setting that cannot state its count is not clean"
                        % (value,)))
                    continue
                if count == 0:
                    out.append(refusal.make("setting_changed", "%s %s" % (ref, name),
                                            "stated present, and its value says "
                                            "no effect: %r" % (value,)))
                    continue
                if wanted_count is not None:
                    if count is None:
                        out.append(refusal.make(
                            "setting_unknown", "%s %s" % (ref, name),
                            "onboarded a count (%r), and the value now cannot "
                            "be read as one: %r" % (want_value, value)))
                        continue
                    if count != wanted_count:
                        out.append(refusal.make(
                            "setting_changed", "%s %s" % (ref, name),
                            "onboarded %r (%d), now %r (%d)"
                            % (want_value, wanted_count, value, count)))
                        continue
            if want_value is not None and state == "present" and value != want_value:
                out.append(refusal.make("setting_changed", "%s %s" % (ref, name),
                                        "onboarded %r, now %r"
                                        % (want_value, value)))
        for name, one in stated.items():
            if name not in expected and one.state == "present":
                out.append(refusal.make("setting_drifted", "%s %s" % (ref, name),
                                        "stated, and the project does not "
                                        "require it"))
            elif expected.get(name) == "not_wanted" and one.state == "present":
                out.append(refusal.make("setting_optional", "%s %s" % (ref, name),
                                        "stated %r; the project does not "
                                        "require it and runs"
                                        % (one.value,)))
        return out


if __name__ == "__main__":
    import cli

    ARGV = sys.argv[1:]
    if not ARGV or ARGV[0] not in ("check", "suite", "prepush", "merge",
                                   "council", "drift"):
        ARGV = ["drift"] + ARGV
    sys.exit(cli.main(ARGV))
