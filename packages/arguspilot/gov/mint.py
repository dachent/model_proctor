#!/usr/bin/env python3
"""mint — PLN-4's assignment at dispatch: one signed fact per started run.

PLN-4 binds a dispatch to the plan through a governor-minted
`arguspilot.assignment/v1`: the ticket, the plan locator and digest, the lane (its
branch) and the run whose lease was taken. `core/assignment.py` has the signing,
the verification and the one-use rule; this module is the producer, and the file
it writes is what `runner.py verify-assignment` reads.

  * **the key is the governor's**, one file under `<gov>/assignment.key`, made once
    from `secrets` and readable only where the governor's root is. A text signed
    with any other key refuses (`grant_missing`), so a lane's own text is not an
    assignment;
  * **the text is one file per ticket**, `<state>/assignments/<ticket>.text`,
    replaced by each mint: the newest is the one a run may verify, and an old one
    is refused by its own expiry (`grant_expired`, `--now` past `expires_at`);
  * **the mint is a ledger fact**: `assignment.mint` writes the nonce event, and
    one `assignment_start` event names what the text was bound to — the lease, the
    run, the branch and the worktree — so the file is never the only record;
  * **no plan, no assignment**: a run with no plan digest has nothing to bind and is
    not minted (`None`), never a text bound to a digest nobody approved.

Stdlib only, Python 3.10.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path

import assignment
import clock
import interfaces as ifc
import plan_home

INTERFACE = "Mint"
KEY_NAME = "assignment.key"
DIR_NAME = "assignments"
ENTITY = "assignment_start"


class MintRefused(RuntimeError):
    """A mint the governor refuses; `code` names why."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail or ""))


def key_path(config):
    """The governor's signing key: one file under the governor's own root."""
    root = (config or {}).get("gov")
    if not root:
        raise MintRefused("gov_root_missing", "the config names no gov root")
    return Path(root) / KEY_NAME


def text_path(config, ticket):
    """Where `runner.py verify-assignment --text-file` reads the assignment."""
    state = (config or {}).get("state")
    if not state:
        raise MintRefused("state_root_missing", "the config names no state root")
    return Path(state) / DIR_NAME / ("%s.text" % (ticket,))


def _key(config):
    path = key_path(config)
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if not value:
            raise MintRefused("key_invalid", "%s is empty" % (path,))
        return value
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(32)
    temporary = path.with_suffix(".key.tmp")
    temporary.write_text(value, encoding="utf-8", newline="")
    os.replace(str(temporary), str(path))
    return value


class _Binding(object):
    """What `assignment.mint` reads: the locator and the digest, and nothing else."""

    def __init__(self, locator, digest):
        self.locator = locator
        self.digest = digest


def _epoch(at):
    moment = clock.now(at)
    try:
        import datetime
        return datetime.datetime.strptime(moment, "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return time.time()


def mint_for_start(governor, target, digest, lease_id, run_id, *, branch=None,
                   worktree=None, at=None):
    """Mint one assignment for a started run, write its text, record the fact.

    `digest` is the plan digest the run starts on and `lease_id`/`run_id` the run
    the governor bound; `branch`/`worktree` say where it works. No plan digest: no
    assignment (`None`), because there is nothing to bind it to.
    """
    if not digest:
        return None
    if not isinstance(lease_id, str) or not lease_id:
        raise MintRefused("lease_missing", "a mint names the lease it was taken under")
    if not isinstance(run_id, str) or not run_id:
        raise MintRefused("run_missing", "a mint names the run it belongs to")
    store = governor.store()
    conn = store.connection()
    known = plan_home.current(conn, target.tracker_ticket)
    locator = (known or {}).get("locator")
    if not locator:
        raise MintRefused("plan_locator_missing",
                          "the ledger holds no locator for %r"
                          % (target.tracker_ticket,))
    if known.get("digest") and known["digest"] != digest:
        raise MintRefused(
            "plan_moved", "the run starts on %s, the home holds %s: a mint binds "
            "the plan the start was given" % (digest[:12], known["digest"][:12]))
    one = assignment.mint(
        store, _Binding(locator, digest), ticket_key=target.tracker_ticket,
        lane=str(target.lane), run_id=run_id,
        request_id="start-%s" % (run_id,),
        nonce=secrets.token_hex(16), key=_key(governor.config),
        clock=lambda: _epoch(at))
    text = text_path(governor.config, target.tracker_ticket)
    text.parent.mkdir(parents=True, exist_ok=True)
    temporary = text.with_suffix(".text.tmp")
    temporary.write_text(one.text(), encoding="utf-8", newline="")
    os.replace(str(temporary), str(text))
    with store.unit(conn):
        revision = store.current_revision(conn, ENTITY, one.assignment_id)
        store.append(conn, ifc.Event(
            event_id="%s:%s:1" % (ENTITY, one.assignment_id), kind="decision",
            entity_type=ENTITY, entity_id=one.assignment_id, at=clock.now(at),
            actor="governor", actor_role="governor",
            ticket_key=target.tracker_ticket, run_id=run_id,
            evidence_hash=digest,
            payload={"assignment_id": one.assignment_id,
                     "ticket_key": target.tracker_ticket,
                     "lane": str(target.lane), "run_id": run_id,
                     "locator": locator, "digest": digest,
                     "lease_id": lease_id, "branch": branch or "",
                     "worktree": worktree or "", "text_path": str(text),
                     # the keyless check (runner.py) compares the text with
                     # THIS record: its sha256, its nonce and its expiry
                     "text_sha256": hashlib.sha256(
                         one.text().encode("utf-8")).hexdigest(),
                     "nonce": one.nonce, "issued_at": one.issued_at,
                     "expires_at": one.expires_at}),
            revision)
    return {"assignment_id": one.assignment_id, "path": str(text),
            "locator": locator, "digest": digest, "lease_id": lease_id,
            "branch": branch or "", "worktree": worktree or "",
            "expires_at": one.expires_at}
