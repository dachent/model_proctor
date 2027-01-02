#!/usr/bin/env python3
"""gov.deadman — the off-machine page when the governor goes quiet (GOV-1).

The governor writes a heartbeat; the dead-man reads it and, when it is older
than 15 minutes, posts the page and **reads the comment back by id**. A page
that was written and not read back is recorded as `written`, not as delivered
(4.3a item 2: delivered = the comment is read back by id).

Two facts this module states and never hides:

* **The delivery is not shown.** The dead-man rule is the tracker's own
  scheduled rule and it is switched on in the owner's W1 sitting (ruling Q8);
  until then the page this module composes and reads back on a fixture is
  recorded with `assured: False`, and the step report says so. A `read_back`
  here proves the page's own path, not that you were told.
* **The restart is the scheduled task's.** This module records that the restart
  belongs to the task setting (`restart: "scheduled_task"`); the task itself is
  registered and probed by P6 (`scripts/install_governor.py`), and no test here
  claims a restart.

The beat itself, and the rule that reads it, are here too: the governor writes
one comment on its heartbeat issue at the end of a completed tick
(`write_tracker_heartbeat`, at most once per `HEARTBEAT_EVERY_S`), and the
tracker's own scheduled rule is `rule_definition` — its condition, its page, and
`run_rule`, the logic it runs on its own clock. Before S7b-2 the governor wrote
no beat at all and carried no rule: the off-machine dead-man had nothing to read.

A second, local beat is here for the other reader: every completed tick appends
one line to `state/heartbeat.jsonl` (`write_heartbeat`), which is what
`read_heartbeat` reads on this machine. It is written last and best effort, and
it never fails a tick that completed.

The heartbeat reader is this module's own: the governor loads nothing from
`harnesses/` (STO-1), and the dead-man's window (15 minutes) is not the
delegate heartbeat's 60 seconds. A half last line is dropped by
`core/half_line.py`, the one rule for it, so a governor killed mid-write is
still read. Python 3.10, stdlib only.
"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
_HERE = Path(__file__).resolve().parent
for _path in (_CORE, _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import clock  # noqa: E402
import gate_base  # noqa: E402
import half_line  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "gov.deadman"
#: V1 k and the S7b row: 15 minutes plus one schedule interval.
STALE_AFTER_S = 900.0
PAGE_STALE = "governor_stale"
PAGE_UNKNOWN = "governor_unknown"
PAGE_KINDS = (PAGE_STALE, PAGE_UNKNOWN)
DELIVERY = ("written", "read_back", "mismatch", "unknown")
#: Where a completed tick leaves its local heartbeat, under the governor's state
#: root. The one name: `write_heartbeat` and every reader of it use this.
HEARTBEAT_NAME = "heartbeat.jsonl"
#: Rotation bound for the local beat. A line is about 140 bytes and a tick is
#: 30 s (a day is under half a megabyte); when the file would exceed this, the
#: last half of the bound is kept and the new line appended. A kill during the
#: rotation leaves either the old file or the new one (`os.replace`).
MAX_HEARTBEAT_BYTES = 512 * 1024
#: The heartbeat's own mark: the one word a heartbeat comment carries, so the
#: rule reads the governor's beat out of an issue that also holds pages.
HEARTBEAT_MARK = "bvh:heartbeat:"
#: How often the beat is written while ticks complete (inside the 15 min
#: window with room for the rule's own interval). A tick that completes sooner
#: writes nothing: the heartbeat is a beat, not a log.
HEARTBEAT_EVERY_S = 300.0
#: The rule's own definition (V1 k): the shortest schedule the tracker offers,
#: stated here so the rule and the code that judges it are one document.
RULE_SCHEMA = "bvh.deadman.rule/1"


def heartbeat_path(state_root):
    """The local heartbeat file of one governor root, as `read_heartbeat` reads it."""
    return Path(state_root) / HEARTBEAT_NAME


def write_heartbeat(state_root, *, pid=None, stage="tick", tick=None, at=None,
                    epoch=None):
    """Append one completed tick's local heartbeat; the one writer of this file.

    Written **last** in a tick: a tick that refused, was killed or never
    finished leaves no line, so a stale file is what a hung or restart-looping
    governor shows. The append is one `os.write` on a file opened for append, so
    a kill between ticks cannot rewrite an earlier line, and a kill inside the
    append leaves a half last line that `read_heartbeat` drops.
    """
    path = heartbeat_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.time() if epoch is None else float(epoch)
    record = {"v": 1, "ts": at, "epoch": stamp,
              "pid": os.getpid() if pid is None else int(pid),
              "stage": str(stage), "tick": tick}
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size + len(line) > MAX_HEARTBEAT_BYTES:
        _rotate(path, size)
    descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(descriptor, line)
    finally:
        os.close(descriptor)
    return record


def _rotate(path, size):
    """Keep the last half of the file, written whole, then append the new line.

    Best effort: a rotation that cannot run (a reader holding the file, a
    volume that refuses the rename) leaves the file as it was and the append
    still happens, so the bound is missed, never the heartbeat.
    """
    try:
        with open(path, "rb") as stream:
            stream.seek(max(0, size - MAX_HEARTBEAT_BYTES // 2))
            tail = stream.read()
        start = tail.find(b"\n")
        body = b"" if start < 0 else tail[start + 1:]
        temporary = path.with_name(path.name + ".new")
        with open(temporary, "wb") as stream:
            stream.write(body)
        os.replace(str(temporary), str(path))
    except OSError:
        return


class DeadmanRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


def read_heartbeat(path):
    """`(record, status)`: `ok`, `absent`, `empty`, `corrupt`, `unreadable`.

    A file that exists and cannot be read is `unreadable`, never `absent`; a
    half last line is dropped (the expected shape after a kill mid-write).
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return None, "unreadable"
    if not raw:
        return None, "empty"
    body, _dropped = half_line.split(raw, True)
    bad = 0
    for line in reversed(gate_base.lines_of(body.decode("utf-8", "replace"))):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(record, dict) and isinstance(record.get("epoch"),
                                                   (int, float)) \
                and not isinstance(record.get("epoch"), bool):
            return record, "ok"
        bad += 1
    return None, "corrupt" if bad else "empty"


# -- the beat on the tracker (the off-machine rule's only input) -----------
def heartbeat_records(comments):
    """Every heartbeat a ticket's comments carry, oldest first.

    A comment is the heartbeat when its body starts with `HEARTBEAT_MARK` and the
    rest is a number: `bvh:heartbeat:<epoch>`. Anything else on the issue — a
    page, a note — is not a beat, and a body that carries the mark with no number
    is a corrupt beat, never a fresh one.
    """
    beats, corrupt = [], 0
    for comment in comments or ():
        body = str(getattr(comment, "body", "") or "")
        if not body.startswith(HEARTBEAT_MARK):
            continue
        text = body[len(HEARTBEAT_MARK):].split()[0] if \
            body[len(HEARTBEAT_MARK):].strip() else ""
        try:
            epoch = float(text)
        except ValueError:
            corrupt += 1
            continue
        if epoch != epoch or epoch in (float("inf"), float("-inf")):
            corrupt += 1
            continue
        beats.append({"epoch": epoch,
                      "comment_id": getattr(comment, "comment_id", None),
                      "at": getattr(comment, "at", None),
                      "pid": None, "stage": "tick"})
    return beats, corrupt


def read_tracker_heartbeat(comments):
    """`(record, status)` from a ticket's comments: `ok`, `absent`, `corrupt`."""
    beats, corrupt = heartbeat_records(comments)
    if beats:
        return beats[-1], "ok"
    return None, ("corrupt" if corrupt else "absent")


def heartbeat_body(epoch, pid=None, stage="tick"):
    """One beat's comment body: the mark and the number, nothing else."""
    return "%s%.3f" % (HEARTBEAT_MARK, float(epoch))


def last_beat_epoch(comments):
    """The newest beat's epoch, or None: what the writer throttles itself with."""
    beats, _corrupt = heartbeat_records(comments)
    return float(beats[-1]["epoch"]) if beats else None


def write_tracker_heartbeat(adapter, ticket, *, epoch, at=None, pid=None,
                            every_s=HEARTBEAT_EVERY_S, intent=None,
                            last_epoch=None):
    """Write one beat on the ticket, unless one was written within `every_s`.

    The adapter is the governor's gated tracker, so the body passes the outbound
    scan like every other write. The intent key is the beat's own — one object
    per beat, and a beat is idempotent by its comment id, never by its text.

    `last_epoch` is what the governor's **own store** remembers of the last beat
    it wrote (K5): when it says the window has not passed, the issue is not read
    at all — otherwise every tick would read every comment of the issue to learn
    that the beat is fresh. A store with no beat (a restart, a new store) passes
    None and the tracker is read once, which is also how a beat another process
    wrote is seen.
    """
    if adapter is None:
        return {"state": "not_configured", "why": "no tracker"}
    if last_epoch is not None and \
            float(epoch) - float(last_epoch) < float(every_s):
        return {"state": "not_due", "epoch": float(last_epoch),
                "next_after_s": round(float(every_s) - (float(epoch) -
                                                        float(last_epoch)), 3)}
    try:
        comments = adapter.read_comments(ticket)
    except Exception as exc:                   # noqa: BLE001 - named, not raised
        return {"state": "not_written", "why": "the issue cannot be read (%s)"
                % type(exc).__name__}
    newest = last_beat_epoch(comments)
    if newest is not None and float(epoch) - newest < float(every_s):
        return {"state": "fresh", "epoch": newest,
                "next_after_s": round(float(every_s) - (float(epoch) - newest), 3)}
    key = intent or ("bvh:heartbeat:%.3f" % float(epoch))
    try:
        delivery = adapter.comment(ticket, heartbeat_body(epoch, pid=pid), key)
    except Exception as exc:                   # noqa: BLE001 - named, not raised
        return {"state": "not_written", "why": "%s: %s"
                % (getattr(exc, "code", type(exc).__name__), str(exc)[:200])}
    return {"state": "written", "epoch": float(epoch),
            "comment_id": getattr(delivery, "remote_id", None), "key": key}


# -- the rule (the tracker's own scheduled rule, V1 k) ---------------------
def rule_definition(*, heartbeat_ticket, page_ticket, interval_s=60,
                    every_s=HEARTBEAT_EVERY_S, stale_after_s=STALE_AFTER_S,
                    owner_mention="@owner"):
    """The off-machine dead-man as a definition, not as a promise.

    The shortest schedule the tracker's automation offers fires the rule; the
    rule reads the newest beat comment on `heartbeat_ticket`, and when it is
    older than `stale_after_s` (or cannot be read) it mentions the owner on
    `page_ticket` once per episode. `restart` states what restarts the
    governor: the scheduled task's own setting, never this rule.
    """
    for name, value in (("heartbeat_ticket", heartbeat_ticket),
                        ("page_ticket", page_ticket)):
        if not isinstance(value, str) or not value.strip():
            raise DeadmanRefused("rule_definition", ifc.ARGUMENT_MISSING,
                                 "no %s" % name)
    return {
        "schema": RULE_SCHEMA,
        "name": "governor-dead-man",
        "schedule": {"kind": "interval", "every_s": int(interval_s),
                     "shortest_known_s": int(interval_s)},
        "read": {"kind": "comment", "ticket": heartbeat_ticket,
                 "mark": HEARTBEAT_MARK},
        "condition": {"heartbeat_older_than_s": float(stale_after_s),
                      "page_when_unreadable": True},
        "page": {"kind": "comment", "ticket": page_ticket,
                 "mention": owner_mention},
        "dedupe": {"key": "condition", "one_page_per_episode": True},
        "restart": "scheduled_task",
        "every_s": float(every_s),
    }


def run_rule(rule, *, at, comments, deliver, read_back=None, state=None,
             known=None, status=None):
    """One run of the rule: what it saw, what it said, and the next state.

    `at` is the rule's own clock (the tracker's, in the smoke), `comments` what
    the heartbeat issue holds, `deliver`/`read_back` the page channel, `known`
    the tracker's own look-up for a page key. Two memories stop a second page:
    the rule's state (this episode was paged) and the tracker itself (`known`),
    which still answers after the rule's own state is lost — a re-registered
    rule, or a restart, does not page twice for one condition.
    """
    if not isinstance(rule, dict) or rule.get("schema") != RULE_SCHEMA:
        raise DeadmanRefused("run_rule", ifc.REQUEST_INVALID,
                             "not a %s definition" % RULE_SCHEMA)
    state = dict(state or {})
    epoch_now = at if isinstance(at, (int, float)) else None
    if epoch_now is None:
        raise DeadmanRefused("run_rule", ifc.ARGUMENT_MISSING,
                             "the rule's clock is a number of seconds")
    if status is None:
        record, status = read_tracker_heartbeat(comments)
    else:
        record = None                  # a read that failed is UNKNOWN, and pages
    decision = decide(record, status, epoch_now,
                      float((rule.get("condition") or {}).get(
                          "heartbeat_older_than_s") or STALE_AFTER_S))
    out = {"at": epoch_now, "status": status, "decision": decision,
           "page": None, "state": state}
    if decision.get("page") is None:
        state["episode"] = None             # the condition cleared
        state["stale_since"] = None
        out["state"] = state
        return out
    if state.get("episode") is None:
        state["episode"] = int(state.get("episodes") or 0) + 1
        state["episodes"] = state["episode"]
        state["stale_since"] = epoch_now
    out["episode"] = state["episode"]
    if state.get("paged_episode") == state["episode"]:
        out["page"] = {"skipped": "this episode was paged"}
        out["state"] = state
        return out
    stamp = _stamp(epoch_now)
    body = body_for(decision, rule["page"]["ticket"], _stamp(epoch_now))
    body = body + "\n\n" + (rule.get("page") or {}).get("mention", "@owner")
    # K1: the key carries the episode — the epoch of the last beat the issue
    # holds (for an absent or unreadable beat, the last one it knows; none at
    # all is "none"). A beat that came back and stopped again is another
    # episode and another page, and the same episode after the rule's state is
    # lost still finds the page the tracker already holds.
    beat = last_beat_epoch(comments)
    episode = ("beat:%.3f" % float(beat)) if beat is not None else "none"
    key = "%s%s" % (KEY_FOR, hashlib.sha256(
        ("%s|%s|%s" % (rule.get("name"), decision.get("page"),
                       episode)).encode("utf-8")
    ).hexdigest()[:16])
    if known is not None:
        try:
            already = known(key)
        except Exception:                      # noqa: BLE001 - unknown is not absent
            already = None
        if already:
            state["paged_episode"] = state["episode"]
            out["page"] = {"skipped": "the tracker already holds this page's key",
                          "key": key, "comment_id": (
                              already.get("remote_id") if isinstance(already, dict)
                              else None)}
            out["state"] = state
            return out
    try:
        sent = deliver({"kind": decision.get("page"),
                        "ticket": rule["page"]["ticket"], "body": body,
                        "at": stamp, "key": key}) or {}
    except Exception as exc:                   # noqa: BLE001 - a rule that cannot page
        out["page"] = {"state": "not_delivered", "why": "%s: %s"
                       % (type(exc).__name__, str(exc)[:200]), "key": key}
        out["state"] = state
        return out
    page = {"state": "written", "key": key, "comment_id": sent.get("comment_id"),
            "delivery": "written"}
    if read_back is not None and sent.get("comment_id"):
        found = read_back(sent.get("comment_id")) or {}
        page["delivery"] = ("read_back" if found.get("id") == sent.get("comment_id")
                            else "unknown")
    if page["delivery"] == "read_back":
        state["paged_episode"] = state["episode"]
    out["page"] = page
    out["state"] = state
    return out


#: The rule's page keys start here, so a page it sent is found by this prefix.
KEY_FOR = "bvh:page:"


def _stamp(epoch):
    """A stored time from seconds (the rule's clock, in the stores' one form)."""
    from datetime import datetime, timezone
    return clock.now(datetime.fromtimestamp(float(epoch), timezone.utc))


def stale(record, now, stale_after_s=STALE_AFTER_S):
    """True when it is old, False when it is fresh, and **None when it cannot be
    judged** — an epoch that is not a finite number, or one in the future (a
    clock step or a value in the wrong unit). None is never "fresh"."""
    if record is None:
        return None
    epoch = record.get("epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
        return None
    if epoch != epoch or epoch in (float("inf"), float("-inf")):
        return None
    if isinstance(epoch, int) and epoch.bit_length() > 64:
        return None
    try:
        now = float(now)
        stroke = now - float(epoch)
    except (OverflowError, ValueError, TypeError):
        return None
    if stroke < 0:
        return None
    return stroke > float(stale_after_s)


def decide(record, status, now, stale_after_s=STALE_AFTER_S):
    """What the dead-man may say: `governor_stale`, `governor_unknown`, or no page.

    A heartbeat that is absent, empty, corrupt, unreadable, future-dated or not a
    number is **UNKNOWN**, and UNKNOWN pages: a dead-man that stays silent
    because it cannot read the heartbeat is the failure it exists to prevent.
    """
    if status != "ok":
        return {"page": PAGE_UNKNOWN, "status": status, "stale": None,
                "why": f"the heartbeat is {status}"}
    verdict = stale(record, now, stale_after_s)
    if verdict is None:
        return {"page": PAGE_UNKNOWN, "status": status, "stale": None,
                "why": "the heartbeat's time cannot be judged"}
    if not verdict:
        return {"page": None, "status": status, "stale": False}
    silent = float(now) - float(record["epoch"])
    return {"page": PAGE_STALE, "status": status, "stale": True,
            "silent_s": round(silent, 3), "window_s": stale_after_s,
            "pid": record.get("pid"), "stage": record.get("stage")}


def body_for(decision, issue, at):
    """The comment's text: what the dead-man saw, and what to look at."""
    if decision.get("page") == PAGE_STALE:
        head = (f"The governor has not written a heartbeat for "
                f"{decision.get('silent_s')} s (window "
                f"{decision.get('window_s')} s, seen at {at}).")
    else:
        head = (f"The governor's heartbeat cannot be read: "
                f"{decision.get('why')} (seen at {at}). This is UNKNOWN, not "
                f"healthy.")
    return (
        head + "\n\n"
        f"- last stage: {decision.get('stage')!r}\n"
        f"- last pid: {decision.get('pid')!r}\n"
        f"- heartbeat status: {decision.get('status')!r}\n"
        f"- issue: {issue}\n\n"
        f"Restart belongs to the scheduled task (`restart=scheduled_task`); "
        f"this page was composed by the dead-man, whose delivery is not shown "
        f"until the owner switches the rule on (W1).")


def page(decision, *, issue, at, deliver, read_back=None):
    """Compose, deliver, and read the comment back by id.

    `deliver(payload)` returns `{"comment_id": ..., "body_sha256": ...}`;
    `read_back(comment_id)` returns the comment as the tracker holds it
    (`{"id": ..., "body_sha256": ...}`). No id is `unknown`, a different hash is
    `mismatch`, and only the same id with the same body is `read_back`.
    """
    if decision.get("page") not in PAGE_KINDS:
        raise DeadmanRefused("page", ifc.REQUEST_INVALID,
                             "no governor to page about")
    body = body_for(decision, issue, at)
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    kind = decision.get("page")
    payload = {"kind": kind, "issue": issue, "body": body,
               "body_sha256": body_hash, "at": at}
    sent = deliver(payload) or {}
    comment_id = sent.get("comment_id")
    record = {"kind": kind, "issue": issue, "at": at,
              "silent_s": decision.get("silent_s"),
              "body_sha256": body_hash, "comment_id": comment_id,
              "delivery": "unknown", "assured": False,
              "restart": "scheduled_task",
              "read_back": None}
    if not comment_id:
        return record
    if read_back is None:
        record["delivery"] = "written"
        return record
    found = read_back(comment_id) or {}
    record["read_back"] = {"id": found.get("id"),
                           "body_sha256": found.get("body_sha256")}
    if not found or not found.get("id"):
        record["delivery"] = "unknown"
    elif found.get("id") != comment_id:
        record["delivery"] = "mismatch"
    elif found.get("body_sha256") != body_hash:
        record["delivery"] = "mismatch"
    else:
        record["delivery"] = "read_back"
    return record


# -- the shipped command: one run of the rule, outside the governor ---------
def _read_back(tracker, ticket, comment_id):
    """The page as the tracker holds it, by id: `{id, body_sha256}` or {}."""
    for one in tracker.read_comments(ticket):
        if str(getattr(one, "comment_id", "")) == str(comment_id):
            body = str(getattr(one, "body", "") or "")
            return {"id": str(comment_id),
                    "body_sha256": hashlib.sha256(
                        body.encode("utf-8")).hexdigest()}
    return {}


def _read_state(path):
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _write_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(state, indent=1, sort_keys=True),
                         encoding="utf-8")
    os.replace(str(temporary), str(path))


def main(argv=None):
    """One run of the dead-man rule, as a process of its own (GOV-1).

    The governor may be hung: this command takes no governor lock, runs no tick
    and restarts nothing — `restart` belongs to the scheduled task's setting
    (`rule_definition`), and registering that task is the owner's. The command
    is complete without it: a scheduler (or a person) calls it, it reads the
    newest beat the tracker holds, decides, and posts the page through the
    outbound gate under a key the tracker keeps, so a second run and a lost
    rule state do not page twice.

    `--config` is the governor's own configuration file (the family, the db,
    the heartbeat and page tickets). `--now` is the rule's clock in epoch
    seconds (the tracker's clock, in the smoke). `--state` is the rule's own
    memory (the episode), defaulting beside the governor's state.

    Exit 0 when the rule ran (a page sent, skipped, or none needed); 2 when the
    command cannot run at all, named on stdout as JSON.
    """
    import argparse
    parser = argparse.ArgumentParser(
        prog="deadman",
        description="one run of the off-machine governor dead-man rule")
    parser.add_argument("--config", required=True,
                        help="the governor's configuration file")
    parser.add_argument("--now", default=None,
                        help="the rule's clock, epoch seconds (default: now)")
    parser.add_argument("--state", default=None,
                        help="the rule's memory (default: <state>/deadman.json)")
    args = parser.parse_args(list(argv if argv is not None else sys.argv[1:]))

    def refused(code, detail):
        print(json.dumps({"state": "refused", "code": code,
                          "detail": detail}, indent=1))
        return 2

    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return refused("config_unreadable", "%s: %s"
                       % (type(exc).__name__, str(exc)[:200]))
    if not isinstance(config, dict):
        return refused("config_unreadable", "the configuration is not an object")
    # STO-1[4]: a release's dead-man is started by its definition, which names
    # the bytecode prefix; a hand start of a release is refused by name, and a
    # development tree says so in the report instead of passing silently.
    import py_start
    start_state, start_code, start_why = py_start.check(config.get("manifest"))
    if start_state in ("refused", "unstarted"):
        return refused(start_code, start_why)
    heartbeat_ticket = str(config.get("heartbeat_ticket") or "").strip()
    page_ticket = str(config.get("page_ticket") or "").strip()
    if not heartbeat_ticket or not page_ticket:
        return refused("argument_missing",
                       "the configuration names both `heartbeat_ticket` and "
                       "`page_ticket`; it names %r and %r"
                       % (heartbeat_ticket, page_ticket))
    now = float(args.now) if args.now not in (None, "") else time.time()
    state_path = args.state or os.path.join(
        str(config.get("state") or "."), "deadman.json")
    try:
        import adapters as adapters_module
        import ledger as ledger_module
        import outbound_gate
        import state_service
        store = ledger_module.Ledger.open(str(state_service.store_path(
            config.get("state") if isinstance(config.get("state"), str) else None,
            config=config)))
    except Exception as exc:                   # noqa: BLE001 - named below
        return refused("store_unreadable", "%s: %s"
                       % (type(exc).__name__, str(exc)[:200]))
    try:
        targets = config.get("targets") or ()
        first = targets[0] if targets and isinstance(targets[0], dict) else {}
        policy = config.get("policy") or first.get("data_policy")
        gate = outbound_gate.OutboundGate(
            conn=store.connection(), lane="deadman", policy=policy)
        built = adapters_module.build(config.get("adapters"), leases=None,
                                      config=config)
        tracker = gate.gated_tracker(built.tracker)
    except Exception as exc:                   # noqa: BLE001 - named
        return refused("adapters_unreadable", "%s: %s"
                       % (type(exc).__name__, str(exc)[:200]))
    rule = rule_definition(heartbeat_ticket=heartbeat_ticket,
                           page_ticket=page_ticket)
    try:
        comments = tracker.read_comments(heartbeat_ticket)
        status = None
    except Exception:                          # noqa: BLE001 - UNKNOWN, pages
        comments, status = [], "unreadable"

    def deliver(page_body):
        sent = tracker.comment(page_body["ticket"], page_body["body"],
                               page_body["key"])
        return {"comment_id": getattr(sent, "remote_id", None)}

    def known(key):
        try:
            found = tracker.lookup_by_key(key)
        except Exception as exc:               # noqa: BLE001 - no key, no page
            if getattr(exc, "code", None) == ifc.KEY_LOOKUP_MISSING:
                return None
            return None
        return {"remote_id": getattr(found, "remote_id", None)}

    out = run_rule(rule, at=now, comments=comments, deliver=deliver,
                   read_back=lambda cid: _read_back(tracker, page_ticket, cid),
                   state=_read_state(state_path), known=known, status=status)
    try:
        _write_state(state_path, out.get("state") or {})
    except OSError as exc:
        return refused("state_unwritable", "%s: %s"
                       % (type(exc).__name__, str(exc)[:200]))
    body = {"state": "ran", "at": _stamp(now), "heartbeat_ticket":
            heartbeat_ticket, "page_ticket": page_ticket,
            "decision": out.get("decision"), "page": out.get("page"),
            "episode": out.get("episode"), "status": out.get("status"),
            "state_file": str(state_path),
            "environment": {"bytecode": start_state, "why": start_why}}
    print(json.dumps(body, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
