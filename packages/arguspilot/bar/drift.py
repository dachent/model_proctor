"""MRG-4: the settings read, the drift page, the budget, and the revokes.

Three duties, each with its own clock:

  * **read** the branch restrictions every 10 minutes and when a webhook says a
    rule may have changed. A webhook is an argument to a function here; no
    listener is built (the lead's ruling 5).
  * **retry** a failed read three times inside a minute and then once a minute,
    so dispatch comes back with the first good read after an outage, and a
    setting that stays unreadable counts as UNKNOWN — never as "no restriction".
  * **page** once per drift: the condition is opened by the key the governor's
    own `pages` module owns (`posted` answers whether it is open), so a second
    tick pages nothing.

Two revokes ride on the same read and are two reasons, never one: a grant that
expired takes with it every approval that relied on it (`grant_expired`), and a
`main` that moved revokes the approval on a PR whose head no longer contains it
(`base_moved`, MRG-3). Both name the PR and the key, and the caller withdraws
through `approval.revoke`.
"""
import os
import sys
import time
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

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
    """One read's answer: the settings, the reasons, and what to withdraw."""

    at: str = ""
    refs: tuple = ()
    reasons: tuple = ()
    pages: tuple = ()
    revokes: tuple = ()
    reads: int = 0
    rate_limited: int = 0
    next_at: float = 0.0

    @property
    def codes(self):
        return [one.code for one in self.reasons]

    def as_dict(self):
        return {"at": self.at, "refs": list(self.refs),
                "reasons": [one.as_dict() for one in self.reasons],
                "pages": [one.as_dict() for one in self.pages],
                "revokes": [one.as_dict() for one in self.revokes],
                "reads": self.reads, "rate_limited": self.rate_limited,
                "next_at": self.next_at}


def _stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def state_of(settings, name, default="unknown"):
    for one in settings or ():
        if one.name == name:
            return one.state
    return default


class Reader:
    """The schedule and the count: when a read runs, and what it cost.

    `read(ref)` answers a list of `SettingView` or raises `RateLimited` /
    `InterfaceRefused`. `page(reason)` delivers a page (the governor passes its
    own `pages.page`); `posted(key)` answers whether a page condition is open,
    so a drift that stays is paged once.
    """

    def __init__(self, *, read, page=None, posted=None, expected=None,
                 clock=None, sleep=None):
        if not callable(read):
            raise refusal.BarRefused("start", ifc.ARGUMENT_MISSING,
                                     "the reader needs a read function")
        self._read = read
        self._page = page
        self._posted = posted or (lambda key: False)
        self._expected = dict(expected or {})
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self.last_read = None
        self.failures = {}                 # ref -> (attempts, first_at, next_at)
        self.requests = 0
        self.rate_limited = 0
        self.first_at = None
        self.elapsed = 0.0

    # -- the schedule -------------------------------------------------------
    def due(self, now=None):
        now = self._clock() if now is None else float(now)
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

    # -- one tick -----------------------------------------------------------
    def tick(self, now=None, webhook=None, refs=(), revokes=(), expiring=()):
        """One call: read when due or on a webhook, then the two revoke classes.

        `refs` are the refs the project relies on (`main`, `integration/*`, every
        configured `release/*`). `revokes` are the approvals whose base moved;
        `expiring` the approvals whose grant has expired. Both are handed in —
        the reader decides nothing about which PR they are on.
        """
        now = self._clock() if now is None else float(now)
        refs = tuple(refs or ())
        reasons, pages, order = [], [], []
        reads, limited = 0, 0
        forced = webhook is not None
        if not forced and not self.due(now):
            next_at = (self.last_read or now) + INTERVAL_S
            return Drift(_stamp(now), refs, (), (), (), 0, 0, next_at)
        for ref in refs:
            settings, why, attempts, limited_here = self._read_ref(ref, now)
            reads += attempts
            limited += limited_here
            if settings is None:
                reasons.append(why)
                order.append(why)
                continue
            for one in self._compare(ref, settings):
                reasons.append(one)
                order.append(one)
        self.last_read = now
        self.requests += reads
        self.rate_limited += limited
        if self.first_at is None:
            self.first_at = now
        self.elapsed = max(0.0, now - self.first_at)
        for one in order:
            key = "%s:%s:%s" % (one.code, one.subject, one.detail[:80])
            if self._posted(key):
                continue
            if self._page is not None:
                self._page(one, key)
            pages.append(one)
        out = []
        for pr, key, reason in (revokes or ()):
            out.append(refusal.make(reason or "base_moved", pr, key))
        for pr, key, reason in (expiring or ()):
            out.append(refusal.make(reason or "grant_expired", pr, key))
        return Drift(_stamp(now), refs, tuple(reasons), tuple(pages), tuple(out),
                     reads, limited, now + INTERVAL_S)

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
        self.failures[ref] = {"attempts": attempts, "first": state["first"],
                              "next": now + RETRY_S}
        return None, last or refusal.make("setting_unknown", ref,
                                          "the read failed"), attempts, limited

    def _compare(self, ref, settings):
        """What the ref says against what the project was onboarded with."""
        out = []
        expected = self._expected.get(ref)
        stated = dict((one.name, one) for one in settings or ())
        if expected is None:
            for one in settings or ():
                if one.state == "unknown":
                    out.append(refusal.make("setting_unknown", "%s %s" % (ref, one.name),
                                            "the setting could not be read"))
            return out
        for name, wanted in expected.items():
            one = stated.get(name)
            state = one.state if one is not None else "absent"
            if state == "unknown":
                out.append(refusal.make("setting_unknown",
                                        "%s %s" % (ref, name),
                                        "the setting could not be read"))
                continue
            if wanted == "present" and state == "absent":
                out.append(refusal.make("setting_absent",
                                        "%s %s" % (ref, name),
                                        "the setting is not set"))
                continue
            if wanted == "absent" and state == "present":
                out.append(refusal.make("setting_drifted",
                                        "%s %s" % (ref, name),
                                        "the setting is now stated"))
                continue
            if wanted == "present" and state == "present" and one.value != \
                    (self._values.get((ref, name)) if hasattr(self, "_values")
                     else None):
                pass
        for name, one in stated.items():
            if expected.get(name, "unknown") == "not_wanted" and \
                    one.state == "present":
                out.append(refusal.make("setting_optional",
                                        "%s %s" % (ref, name),
                                        "stated, and the project does not "
                                        "require it"))
        return out




if __name__ == "__main__":
    import cli

    ARGV = sys.argv[1:]
    if not ARGV or ARGV[0] not in ("check", "suite", "prepush", "merge",
                                   "council", "drift"):
        ARGV = ['drift'] + ARGV
    sys.exit(cli.main(ARGV))
