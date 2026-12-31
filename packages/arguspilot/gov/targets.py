#!/usr/bin/env python3
"""targets — a dispatch target's configuration, validated before anything runs.

STO-7 and CFG-1: data handling is each project's own business, and its target
config carries a `data_policy` (scan, whether the outbound scan fails closed,
what may be published). This module reads that document and refuses it when it is
invalid or names a scan that is not wired — dispatch is then refused, never
defaulted:

  * a **missing** `data_policy` is `policy_refused` (the field is required); it is
    never filled in with a default, because a default policy is a policy nobody
    chose;
  * a policy that does not validate, or names an unwired scan, is refused with
    the scan's own name (`outbound_scan.scanner_for` raises `ConfigRefused`);
  * a lane name the outbound gate would refuse is refused here too, so a target
    that could never write is not dispatched to;
  * `extra` keys are refused by name: a config the reader does not understand is
    a config it cannot honour;
  * a `base_ref` is normalised **once**, when the targets are loaded (one known
    prefix removed by `refs.normalise`), so every reader after that sees the one
    bare name; a spelling no branch name can be read from, and a base that is
    present but empty or blank, are refused at that load by name.

One validator, not two: the policy is checked by
`interfaces.validate_data_policy` (S1b's engine), the same call the gate makes.

Stdlib only, Python 3.10.
"""
import os
import sys
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
for _path in (os.path.join(_REPO, "core"), _HERE, os.path.join(_PKG, "bar")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import outbound_scan  # noqa: E402

INTERFACE = "Target"
SCHEMA = "bvh.target/v1"
REQUIRED = ("key", "lane", "repo", "tracker_ticket", "base_ref", "data_policy")
OPTIONAL = ("selection",)


class TargetRefused(RuntimeError):
    """A target config this module will not dispatch to."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Target(NamedTuple):
    """One dispatch target: where the work is, and what may leave it."""

    key: str
    lane: str
    repo: str
    tracker_ticket: str
    base_ref: str
    policy: dict
    selection: dict

    def as_dict(self):
        return {"key": self.key, "lane": self.lane, "repo": self.repo,
                "tracker_ticket": self.tracker_ticket,
                "base_ref": self.base_ref, "selection": dict(self.selection)}


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise TargetRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
    return value


def _lane(value, call="read"):
    """The same rule the outbound gate applies to a lane, applied once here."""
    lane = _text(value, call, "lane")
    if lane != lane.strip() or any(character.isspace() for character in lane) \
            or "\\" in lane:
        raise TargetRefused(call, ifc.REQUEST_INVALID,
                            "the lane %r is not a lane the gate can use" % lane)
    if lane.startswith("/") or lane.endswith("/") or "//" in lane \
            or ".." in lane.split("/"):
        raise TargetRefused(call, ifc.REQUEST_INVALID,
                            "the lane %r has an empty or escaping segment" % lane)
    return lane


def base_name(value, *, call="read"):
    """The bare branch name a base spelling names; an unreadable one refuses.

    BC-1: the one reading of a target's base, called when the target is loaded
    (`loaded`) and nowhere else. `refs.normalise` removes one known prefix
    (`refs/heads/`, `refs/remotes/<remote>/`, `<remote>/`) and refuses what no
    branch name can be read from, so a tag or a pull-request ref is a refusal
    here rather than a branch nothing else recognises. A reader that receives a
    loaded document takes its `base_ref` as the bare name; a second removal
    would turn `refs/heads/origin/x` into `x` and read the wrong branch.
    """
    import refs as refs_module
    try:
        return refs_module.normalise(value, call)
    except Exception as exc:                   # noqa: BLE001 - named below
        raise TargetRefused(
            call, ifc.REQUEST_INVALID,
            "the base %r cannot be read as a branch name (%s)"
            % (value, getattr(exc, "detail", "") or exc)) from None


def loaded(document, *, call="load"):
    """The same target document with its base bare (BC-1).

    A base branch is normalised **once**, here, where the target is loaded: every
    reader after this one -- the open pull requests' filter, the owner channel's
    declared names, the landed stage, the bar -- sees the one bare name, whatever
    spelling the config used, and none of them converts it again. A base that is
    present but is no name at all (empty, blank, not text) is refused here, by
    name, like a spelling no branch can be read from.
    """
    if not isinstance(document, dict) or "base_ref" not in document:
        return document
    ref = document["base_ref"]
    if not isinstance(ref, str) or not ref.strip():
        raise TargetRefused(
            call, ifc.REQUEST_INVALID,
            "the target %r names the base %r, which is no branch name"
            % (document.get("key"), ref))
    name = base_name(ref, call=call)
    if name == ref:
        return document
    body = dict(document)
    body["base_ref"] = name
    return body


def load_all(documents, *, call="load"):
    """Every target document with its base bare; the first unreadable one refuses."""
    if not isinstance(documents, (list, tuple)):
        return documents
    return tuple(loaded(one, call=call) for one in documents)


def read(document, *, call="read"):
    """Validate one target document and return the target."""
    if not isinstance(document, dict):
        raise TargetRefused(call, ifc.REQUEST_INVALID,
                            "a target is an object, not %s"
                            % type(document).__name__)
    missing = [name for name in REQUIRED if name not in document]
    if "data_policy" in missing:
        raise TargetRefused(
            call, ifc.POLICY_REFUSED,
            "target %r has no data_policy: the field is required (CFG-1) and a "
            "default would be a policy nobody chose (STO-7)"
            % (document.get("key"),))
    if missing:
        raise TargetRefused(call, ifc.ARGUMENT_MISSING,
                            "the target names no %s" % ", ".join(missing))
    unknown = sorted(set(document) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        raise TargetRefused(call, ifc.REQUEST_INVALID,
                            "the target carries unknown key(s) %s: a config this "
                            "reader does not understand is not one it can "
                            "honour" % unknown)
    key = _text(document["key"], call, "key")
    lane = _lane(document["lane"], call)
    repo = _text(document["repo"], call, "repo")
    ticket = _text(document["tracker_ticket"], call, "tracker_ticket")
    # the base was normalised once, at the load (`loaded`); a document read
    # outside that load is taken as it stands, never converted a second time
    base = _text(document["base_ref"], call, "base_ref")
    policy = document["data_policy"]
    if policy is None:
        raise TargetRefused(
            call, ifc.POLICY_REFUSED,
            "target %r has no data_policy: the field is required (CFG-1) and a "
            "default would be a policy nobody chose (STO-7)" % key)
    if not isinstance(policy, dict):
        raise TargetRefused(call, ifc.POLICY_REFUSED,
                            "target %r: data_policy is not an object" % key)
    try:
        checked = ifc.validate_data_policy(policy)
    except ifc.InterfaceRefused as exc:
        raise TargetRefused(call, exc.code,
                            "target %r: data_policy %s"
                            % (key, exc.detail or "")) from None
    try:
        outbound_scan.scanner_for(checked)
    except outbound_scan.ConfigRefused as exc:
        raise TargetRefused(
            call, ifc.POLICY_REFUSED,
            "target %r names a scan that is not wired: %s" % (key, exc)) from None
    selection = document.get("selection") or {}
    if not isinstance(selection, dict):
        raise TargetRefused(call, ifc.REQUEST_INVALID,
                            "target %r: selection is not an object" % key)
    return Target(key, lane, repo, ticket, base, checked, dict(selection))


def read_all(documents, **kwargs):
    """Every target, and the first refusal stops the list (nothing half-read)."""
    if documents is None:
        return []
    if not isinstance(documents, (list, tuple)):
        raise TargetRefused("read_all", ifc.REQUEST_INVALID,
                            "targets is a list, not %s"
                            % type(documents).__name__)
    out = []
    seen = set()
    for document in documents:
        target = read(document, **kwargs)
        if target.key in seen:
            raise TargetRefused("read_all", ifc.DUPLICATE_EVENT,
                                "two targets carry the key %r" % target.key)
        seen.add(target.key)
        out.append(target)
    return out


def require_dispatchable(target, *, preflight=None, call="dispatch"):
    """The two refusals that stop dispatch before any slot is taken.

    `preflight` is the seat verdict (P5's) when the caller has one: `None` is
    "not given", and a mapping whose `ok` is not True is a refusal that names
    the target. A target that already failed validation never reaches here.
    """
    if not isinstance(target, Target):
        raise TargetRefused(call, ifc.ARGUMENT_MISSING, "not a validated target")
    if preflight is not None and preflight.get("ok") is not True:
        raise TargetRefused(
            call, ifc.POLICY_REFUSED,
            "target %r: the seat preflight did not pass (%s)"
            % (target.key, preflight.get("reason") or preflight.get("state")))
    return target
