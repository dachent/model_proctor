#!/usr/bin/env python3
"""project_config — CFG-1: one versioned project config, one validator.

The shape is `contracts/project-config.schema.json` and this module is its
validator. The repo is stdlib-only, so the schema file documents the shape to a
reader and this module enforces it;
`Shape::test_the_schema_is_not_believed_about_what_it_requires` keeps the two in
step by behaviour.

Four properties the step depends on:

  * **A new project is a config, not a code change** (CFG-1, R038/R042). The
    module names no host and no project: two invented targets validate through
    the same call. The provider kind is the closed list the adapters have.
  * **Exactly one tracker** (CFG-1). A `kind` that is a list, a second provider
    block, or a `tracker` that is itself a list is refused by name.
  * **Tighten-only.** A config may narrow what the shipped modules ship and may
    never widen it: every floor is read from the module that owns it
    (`timeout_stack`, `decisions`), never repeated as a literal. A setting stated
    in two places with two values is refused: a config that means two things is
    not a config.
  * **Nothing silently empty.** Number bounds are finite and stated; an id or a
    kind is a strict pattern with no space; a URL carrying credentials is
    refused and never echoed; `plan_home.allowed_authors` left out or empty means
    **nobody** may edit the plan.

`data_policy` is validated by `interfaces.validate_data_policy`, which is
`scan_engine.validate_policy`: the config and an outbound write read the same
object through the same call, so they cannot disagree (STO-7). The one key the
plan puts there beyond the scan's own — what may be published and where (plan
line 178) — is `publish`, and the engine validates it.

Refusals are `interfaces.InterfaceRefused` with an existing code:
`schema_refused` for the shape and `policy_refused` for the policy. No code is
added to `interfaces.CODES` (R-S2-3).

Stdlib only, Python 3.10.

CLI:
  python core/project_config.py --config <path> [--json]
"""
import argparse
import copy
import json
import math
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import decisions  # noqa: E402
import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import timeout_stack  # noqa: E402

SCHEMA = "bvh.project-config/v1"
SCHEMA_FILE = os.path.join(os.path.dirname(_HERE), "contracts",
                           "project-config.schema.json")
INTERFACE = "ProjectConfig"

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("ctl-cfg-1-project-config",)

TOP_KEYS = ("schema", "project_id", "tracker", "code", "selection", "plan_home",
            "verification", "publish", "settings", "policy", "data_policy")
TRACKER_KEYS = ("kind", "url", "project", "blocks_link")
CODE_KEYS = ("host", "repo", "default_branch")
SELECTION_KEYS = ("keys", "epic", "milestone")
PLAN_HOME_KEYS = ("kind", "allowed_authors")
# PLN-1: the ticket is the only plan home, so "comment on the ticket" is the
# only kind there is; a config naming a second home has nowhere to put a plan.
PLAN_HOME_KINDS = ("comment",)
VERIFICATION_KEYS = ("trusted_commands", "verify_timeout_s",
                     "stagnation_threshold", "max_dispatches",
                     "dispatch_timeout_s", "grace_s", "lanes")
PUBLISH_KEYS = ("auto_publish_generated", "credential_profile")
# CFG-2/MRG-4 (lead ruling 2026-12-24, point 1): the branches a project releases
# from are named here, not passed as arguments.
SETTINGS_KEYS = ("release_refs",)

# The providers the adapters have. A kind outside it is a project asking for an
# adapter nobody wrote, which is refused here rather than discovered later.
TRACKER_KINDS = ("jira", "bitbucket", "fixture")

# An id or a host: lower case, no space, no glob. A name with a space makes one
# project two ids in the ledger and the leases.
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
# A release ref: the full name, with at most one trailing star.
REF_PATTERN = re.compile(r"^refs/heads/[A-Za-z0-9._/-]+\*?$")
URL_PATTERN = re.compile(r"^(?P<scheme>https?)://(?P<host>[^/@\s:]+)(?::\d+)?"
                         r"(?P<path>/[^\s@]*)?$")

# A24: the two link names whose direction is known (the same closed list
# readiness reads). The value names the link that means "must be complete first".
BLOCKS_LINKS = ("is blocked by", "blocks")

# The shipped floors, read from their owners. A config may only tighten them.
FLOORS = {
    "verify_timeout_s": timeout_stack.DEFAULT_VERIFY_TIMEOUT_S,
    "stagnation_threshold": decisions.STAGNATION_THRESHOLD,
    "max_dispatches": decisions.DEFAULT_MAX_DISPATCHES,
}
# Finite bounds: a timeout of 1e999 is a verifier with no limit, and one of 0 is
# a verifier that never runs.
MAX_TIMEOUT_S = 86400.0
MAX_DISPATCH_TIMEOUT_S = 86400.0
MAX_GRACE_S = float(timeout_stack.KILL_GRACE_MAX_S)

# `policy` restates the same floors; anything else there is a value nobody reads.
POLICY_KEYS = ("verify_timeout_s", "stagnation_threshold", "max_dispatches")


def _shape(call, detail):
    """The one shape refusal: a documented code and the field named."""
    raise ifc.InterfaceRefused(INTERFACE, call, ifc.SCHEMA_REFUSED, detail)


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        _shape(where, "must be a non-empty string")
    return value


def _name(value, where):
    """An id, a host or a kind: a strict pattern with no space."""
    _text(value, where)
    if not NAME_PATTERN.match(value):
        _shape(where, "%r is not a name: lower case letters, digits, and "
                      "'.', '-' or '_' between them" % (value,))
    return value


def _object(value, where):
    if not isinstance(value, dict):
        _shape(where, "must be an object")
    return value


def _keys(value, allowed, where):
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        _shape(where, "unknown key: %s (known: %s)"
               % (unknown, sorted(allowed)))
    return value


def _text_list(value, where, allow_empty=False):
    if not isinstance(value, list):
        _shape(where, "must be a list")
    if not value and not allow_empty:
        _shape(where, "must name at least one entry")
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            _shape(where, "entries must be non-empty strings")
    return value


def _number(value, where, *, low=None, high=None):
    """A finite number inside its bounds; never an infinity, never a NaN."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _shape(where, "must be a number")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        _shape(where, "%r is not a number a store can hold" % (value,))
    if not math.isfinite(number):
        _shape(where, "%r is not finite: a limit that is not a number is no "
                      "limit" % (value,))
    if low is not None and number < low:
        _shape(where, "%r is below %r" % (value, low))
    if high is not None and number > high:
        _shape(where, "%r is above %r" % (value, high))
    return number


def _whole(value, where, *, low=1, high=None):
    if isinstance(value, bool) or not isinstance(value, int):
        _shape(where, "must be a whole number")
    if value < low:
        _shape(where, "%r is below %r" % (value, low))
    if high is not None and value > high:
        _shape(where, "%r is above %r" % (value, high))
    return value


def _section(config, name, required=True):
    if name not in config:
        if required:
            _shape(name, "required (CFG-1)")
        return None
    return _object(config[name], name)


def _tracker(config):
    tracker = _section(config, "tracker")
    _keys(tracker, TRACKER_KEYS, "tracker")
    if "kind" not in tracker:
        _shape("tracker.kind", "required: exactly one tracker.kind (CFG-1)")
    if isinstance(tracker["kind"], (list, tuple)):
        _shape("tracker.kind", "exactly one provider: got %r"
               % (list(tracker["kind"]),))
    kind = _name(tracker["kind"], "tracker.kind")
    if kind not in TRACKER_KINDS:
        _shape("tracker.kind", "%r is not a provider the adapters have: %s"
               % (kind, list(TRACKER_KINDS)))
    if "url" in tracker:
        _url(tracker["url"], "tracker.url")
    if "project" in tracker:
        _text(tracker["project"], "tracker.project")
    if "blocks_link" in tracker:
        link = _text(tracker["blocks_link"], "tracker.blocks_link")
        if link not in BLOCKS_LINKS:
            _shape("tracker.blocks_link", "%r is not a known link: %s"
                   % (link, list(BLOCKS_LINKS)))
        tracker["blocks_link"] = link
    else:
        tracker["blocks_link"] = BLOCKS_LINKS[0]
    return tracker


def _url(value, where):
    """An http(s) URL with no credentials. The refusal never repeats the value."""
    _text(value, where)
    if "@" in value:
        # a URL with user:password in it is a credential in a config file; the
        # refusal says so and never prints it
        _shape(where, "carries credentials (user@host): refused, and not "
                      "repeated here")
    if not URL_PATTERN.match(value):
        _shape(where, "must be an http(s) URL with a host and no credentials")
    return value


def _code(config):
    code = _section(config, "code")
    _keys(code, CODE_KEYS, "code")
    if "host" not in code:
        _shape("code.host", "required (CFG-1)")
    _name(code["host"], "code.host")
    if "repo" in code:
        repo = _text(code["repo"], "code.repo")
        if not re.match(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$", repo):
            _shape("code.repo", "%r is not owner/name" % (repo,))
    if "default_branch" in code:
        branch = _text(code["default_branch"], "code.default_branch")
        if any(char.isspace() for char in branch):
            _shape("code.default_branch", "a branch name carries no space")
    return code


def _selection(config):
    selection = _section(config, "selection")
    _keys(selection, SELECTION_KEYS, "selection")
    named = [name for name in SELECTION_KEYS
             if selection.get(name) not in (None, "", [])]
    if len(named) != 1:
        # union or intersection is stated nowhere, so two of them is two
        # readings of one config
        _shape("selection", "names exactly one of %s, got %s"
               % (list(SELECTION_KEYS), named or "none"))
    if "keys" in selection and selection["keys"] not in (None, ""):
        _text_list(selection["keys"], "selection.keys")
    for name in ("epic", "milestone"):
        if selection.get(name) is not None:
            _text(selection[name], "selection." + name)
    return selection


def _plan_home(config):
    home = _section(config, "plan_home")
    _keys(home, PLAN_HOME_KEYS, "plan_home")
    if "kind" not in home:
        _shape("plan_home.kind", "required (PLN-1)")
    if home["kind"] not in PLAN_HOME_KINDS:
        _shape("plan_home.kind", "%r is not a plan home; the ticket is the only "
                                 "one: %s" % (home["kind"],
                                              list(PLAN_HOME_KINDS)))
    authors = home.get("allowed_authors")
    if authors is None:
        authors = []
    else:
        _text_list(authors, "plan_home.allowed_authors", allow_empty=True)
    # absent or empty is nobody: the plan is the owner's, and a project that
    # names no author has none — stated here so P4 reads one meaning
    home["allowed_authors"] = list(authors)
    return home


def _floors(values, where):
    """The tighten-only floors, one validator for `verification` and `policy`."""
    floors = {}
    floor = FLOORS["verify_timeout_s"]
    timeout = _number(values.get("verify_timeout_s", floor),
                      where + ".verify_timeout_s", low=floor,
                      high=MAX_TIMEOUT_S)
    floors["verify_timeout_s"] = timeout
    threshold = _whole(values.get("stagnation_threshold",
                                 FLOORS["stagnation_threshold"]),
                       where + ".stagnation_threshold", low=1,
                       high=FLOORS["stagnation_threshold"])
    floors["stagnation_threshold"] = threshold
    dispatches = _whole(values.get("max_dispatches", FLOORS["max_dispatches"]),
                        where + ".max_dispatches", low=1,
                        high=FLOORS["max_dispatches"])
    floors["max_dispatches"] = dispatches
    return floors


def _verification(config):
    verification = _section(config, "verification")
    _keys(verification, VERIFICATION_KEYS, "verification")
    commands = verification.get("trusted_commands")
    if commands is None:
        _shape("verification.trusted_commands",
               "required: the commands a verify may run, as argv")
    if not isinstance(commands, list) or not commands:
        _shape("verification.trusted_commands", "must be a non-empty list of argv")
    for argv in commands:
        if isinstance(argv, str):
            _shape("verification.trusted_commands",
                   "%r is a command string; argv is required" % (argv,))
        if not isinstance(argv, list) or not argv:
            _shape("verification.trusted_commands",
                   "each entry is a non-empty argv list")
        for part in argv:
            if not isinstance(part, str) or not part.strip():
                _shape("verification.trusted_commands",
                       "argv entries must be non-empty strings")
            if any(char.isspace() for char in part):
                # "python -m unittest" in one item is a command line wearing
                # argv's clothes
                _shape("verification.trusted_commands",
                       "%r holds a space: one argument per item" % (part,))
        if len(argv) < 2:
            _shape("verification.trusted_commands",
                   "an argv needs a program and at least one argument")
    verification.update(_floors(verification, "verification"))
    if "lanes" in verification:
        lanes = verification["lanes"]
        _text_list(lanes, "verification.lanes")
        unknown = sorted(set(lanes) - set(decisions.LANES))
        if unknown:
            _shape("verification.lanes",
                   "%s is not a lane of the plan (%s)"
                   % (unknown, list(decisions.LANES)))
    sized = [name for name in ("dispatch_timeout_s", "grace_s")
             if name in verification]
    if sized and len(sized) != 2:
        _shape("verification", "dispatch_timeout_s and grace_s go together")
    if sized:
        timeout_s = _number(verification["dispatch_timeout_s"],
                            "verification.dispatch_timeout_s", low=0.001,
                            high=MAX_DISPATCH_TIMEOUT_S)
        grace_s = _number(verification["grace_s"], "verification.grace_s",
                          low=0.001, high=MAX_GRACE_S)
        violations = timeout_stack.validate_stack(
            timeout_stack.stack_layers(timeout_s, grace_s))
        if violations:
            _shape("verification.grace_s",
                   "the timeout stack does not nest: %s"
                   % "; ".join(violations))
        verification["dispatch_timeout_s"] = timeout_s
        verification["grace_s"] = grace_s
    return verification


def _publish(config):
    publish = _section(config, "publish", required=False)
    if publish is None:
        # A11: publishing is an act, so absent is false.
        return {"auto_publish_generated": False, "credential_profile": None}
    _keys(publish, PUBLISH_KEYS, "publish")
    auto = publish.get("auto_publish_generated", False)
    if not isinstance(auto, bool):
        _shape("publish.auto_publish_generated",
               "must be a boolean, not %r" % (auto,))
    profile = publish.get("credential_profile")
    if auto:
        if profile is None:
            _shape("publish.credential_profile",
                   "required when auto_publish_generated is true: the profile "
                   "that holds the issue-edit scope")
        _name(profile, "publish.credential_profile")
    elif profile is not None:
        _name(profile, "publish.credential_profile")
    publish["auto_publish_generated"] = auto
    publish.setdefault("credential_profile", None)
    return publish


def _settings(config):
    """CFG-2/MRG-4: the refs a project's settings are read on, named here."""
    settings = _section(config, "settings")
    _keys(settings, SETTINGS_KEYS, "settings")
    if "release_refs" not in settings:
        _shape("settings.release_refs",
               "required: the release refs the preflight reads (an empty list "
               "states that the project has none)")
    refs = settings["release_refs"]
    if not isinstance(refs, list):
        _shape("settings.release_refs", "must be a list of ref names")
    for ref in refs:
        if not isinstance(ref, str) or not REF_PATTERN.match(ref):
            # a short name, a glob with a bracket or a star in the middle would
            # leave a branch unread in silence
            _shape("settings.release_refs",
                   "%r is not refs/heads/<name> with at most one trailing *"
                   % (ref,))
    if len(set(refs)) != len(refs):
        _shape("settings.release_refs", "a ref is named twice")
    settings["release_refs"] = list(refs)
    return settings


def _policy(config, verification, stated_verification=None):
    """A policy that weakens a floor is refused; one that says nothing is empty.

    A floor stated under `policy` is the project's value for the same setting: it
    lands in `verification`, and a value stated in both places must agree — one
    setting with two values is two configs.
    """
    policy = _section(config, "policy")
    _keys(policy, POLICY_KEYS, "policy")
    stated = (config.get("verification") or {}) \
        if stated_verification is None else stated_verification
    floors = _floors(policy, "policy")
    for name in POLICY_KEYS:
        if name not in policy:
            continue
        value = floors[name]
        if name in stated and stated[name] != value:
            _shape("policy." + name,
                   "%r here and %r under verification: one setting, one value"
                   % (value, stated[name]))
        verification[name] = value
    return policy


def validate(config):
    """Validate one project config and return it with the defaults filled in."""
    config = copy.deepcopy(_object(config, "config"))
    _keys(config, TOP_KEYS, "config")
    if config.get("schema") != SCHEMA:
        _shape("schema", "must be %r, got %r" % (SCHEMA, config.get("schema")))
    if "project_id" not in config:
        _shape("project_id", "required (CFG-1)")
    project_id = _name(config["project_id"], "project_id")

    tracker = _tracker(config)
    code = _code(config)
    selection = _selection(config)
    plan_home = _plan_home(config)
    # what the file stated, before the defaults are filled in: a policy value is
    # compared with what the project wrote, not with a floor it never named
    stated_verification = copy.deepcopy(config.get("verification") or {})
    verification = _verification(config)
    publish = _publish(config)
    settings = _settings(config)
    policy = _policy(config, verification, stated_verification)

    if "data_policy" not in config:
        _shape("data_policy", "required (CFG-1, STO-7)")
    # One validator, not two: the config and an outbound write read the same
    # object through the same call (STO-7).
    data_policy = ifc.validate_data_policy(copy.deepcopy(config["data_policy"]))
    if publish["auto_publish_generated"] and \
            "plan" not in data_policy["publish"]["surfaces"]:
        # permission to publish what we generated, with no surface that may be
        # written, is a setting that means nothing
        _shape("publish.auto_publish_generated",
               "the data_policy opens no 'plan' surface, so nothing could be "
               "published")

    normalised = copy.deepcopy(config)
    normalised.update({"schema": SCHEMA, "project_id": project_id,
                       "tracker": tracker, "code": code, "selection": selection,
                       "plan_home": plan_home, "verification": verification,
                       "publish": publish, "settings": settings,
                       "policy": policy, "data_policy": data_policy})
    return normalised


def load(path, is_windows=None):
    """Read one config file through `gate_base` and validate it.

    An empty, missing, unreadable or too deeply nested file is a refusal with its
    counts (CTL-2): a config that cannot be read never reads as an empty project.
    """
    try:
        document = gate_base.read_json_file(path, name="config",
                                           is_windows=is_windows)
    except RecursionError:
        _shape("config", "the file nests too deeply to read")
    return validate(document)


def blocks_link(config):
    """A24: the link that means "must be complete first"."""
    return config["tracker"].get("blocks_link") or BLOCKS_LINKS[0]


def publish_surfaces(config):
    """What may be published, from the one validated `data_policy.publish`."""
    return frozenset(config["data_policy"].get("publish", {}).get("surfaces", ()))


def may_publish(config, surface):
    """Whether the project's policy opens this outbound surface at all."""
    return surface in publish_surfaces(config)


def plan_authors(config):
    """PLN-1: who may author the plan. Absent or empty is nobody."""
    return tuple(config["plan_home"].get("allowed_authors") or ())


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Validate one project config (CFG-1).")
    parser.add_argument("--config", required=True, metavar="PATH")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        config = load(args.config)
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": str(exc),
                          "counts": exc.counts}, indent=2))
        return 2
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "field": exc.call, "detail": exc.detail}, indent=2))
        return 2
    report = dict(config)
    report["ok"] = True
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
