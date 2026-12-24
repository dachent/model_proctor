#!/usr/bin/env python3
"""project_config — CFG-1: one versioned project config, one validator.

The shape is `contracts/project-config.schema.json` and this module is its
validator. The repo is stdlib-only, so the schema file documents the shape to a
reader and this module enforces it;
`Shape::test_the_shipped_schema_file_names_the_same_version` keeps the two in
step.

Three properties the step depends on:

  * **A new project is a config, not a code change** (CFG-1, R038/R042). The
    module names no provider and no host: `tracker.kind` and `code.host` are
    text, and two invented targets validate through the same call.
  * **Exactly one tracker** (CFG-1). A `kind` that is a list, a second provider
    block, or a `tracker` that is itself a list is refused by name — "exactly one
    `tracker.kind`" is a rule about shape, not about a provider vocabulary.
  * **Tighten-only.** A config may narrow what the shipped modules ship and may
    never widen it: every floor below is read from the module that owns it
    (`timeout_stack`, `decisions`), never repeated as a literal, so the two
    cannot drift.

`data_policy` is validated by `interfaces.validate_data_policy`, which is
`scan_engine.validate_policy`: the config and an outbound write read the same
object through the same call, so they cannot disagree (STO-7). The one key the
plan puts there beyond the scan's own — what may be published and where (plan
line 178) — is `publish`, and it is validated by that engine too.

Refusals are `interfaces.InterfaceRefused` with an existing code:
`schema_refused` for the shape and `policy_refused` for the policy. No code is
added to `interfaces.CODES` here (R-S2-3).

Stdlib only, Python 3.10.

CLI:
  python core/project_config.py --config <path> [--json]
"""
import argparse
import copy
import json
import os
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
# from are named here, not passed as arguments. `release_refs` is required and
# may be empty — a project states that it has none — and a ref the settings
# preflight cannot read is UNKNOWN and refuses dispatch (S-PLN-D reads this).
SETTINGS_KEYS = ("release_refs",)

# A24: the link that means "this key must be complete first". The provider's
# inward link is the default; a project whose board words it differently names
# its own, and every adapter normalises into `TicketView.dependencies`.
DEFAULT_BLOCKS_LINK = "is blocked by"

# The shipped floors, read from their owners. A config may only tighten them.
FLOORS = {
    "verify_timeout_s": timeout_stack.DEFAULT_VERIFY_TIMEOUT_S,
    "stagnation_threshold": decisions.STAGNATION_THRESHOLD,
    "max_dispatches": decisions.DEFAULT_MAX_DISPATCHES,
}


def _shape(call, detail):
    """The one shape refusal: a documented code and the field named."""
    raise ifc.InterfaceRefused(INTERFACE, call, ifc.SCHEMA_REFUSED, detail)


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        _shape(where, "must be a non-empty string")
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


def _number(value, where):
    # bool is an int subclass; True must not pass as a timeout.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _shape(where, "must be a number")
    return float(value)


def _whole(value, where, minimum=1):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        _shape(where, "must be a whole number >= %d" % minimum)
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
    _text(tracker["kind"], "tracker.kind")
    for name in ("url", "project"):
        if name in tracker:
            _text(tracker[name], "tracker." + name)
    if "blocks_link" in tracker:
        _text(tracker["blocks_link"], "tracker.blocks_link")
        tracker["blocks_link"] = tracker["blocks_link"].strip()
    else:
        tracker["blocks_link"] = DEFAULT_BLOCKS_LINK
    return tracker


def _code(config):
    code = _section(config, "code")
    _keys(code, CODE_KEYS, "code")
    if "host" not in code:
        _shape("code.host", "required (CFG-1)")
    _text(code["host"], "code.host")
    for name in ("repo", "default_branch"):
        if name in code:
            _text(code[name], "code." + name)
    return code


def _selection(config):
    selection = _section(config, "selection")
    _keys(selection, SELECTION_KEYS, "selection")
    if "keys" in selection:
        _text_list(selection["keys"], "selection.keys", allow_empty=True)
    for name in ("epic", "milestone"):
        if name in selection and selection[name] is not None:
            _text(selection[name], "selection." + name)
    if not (selection.get("keys") or selection.get("epic")
            or selection.get("milestone")):
        _shape("selection", "names nothing: keys, epic or milestone")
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
    if "allowed_authors" in home:
        _text_list(home["allowed_authors"], "plan_home.allowed_authors")
    return home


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

    floor = FLOORS["verify_timeout_s"]
    timeout = verification.get("verify_timeout_s", floor)
    _number(timeout, "verification.verify_timeout_s")
    if float(timeout) < floor:
        _shape("verification.verify_timeout_s",
               "%r is below the shipped floor %r: a config may raise the "
               "verifier budget, never lower it" % (timeout, floor))
    verification["verify_timeout_s"] = timeout

    threshold = verification.get("stagnation_threshold",
                                 FLOORS["stagnation_threshold"])
    _whole(threshold, "verification.stagnation_threshold")
    if threshold > FLOORS["stagnation_threshold"]:
        _shape("verification.stagnation_threshold",
               "%r waits longer than the shipped %r: a config may switch "
               "sooner, never later"
               % (threshold, FLOORS["stagnation_threshold"]))
    verification["stagnation_threshold"] = threshold

    dispatches = verification.get("max_dispatches", FLOORS["max_dispatches"])
    _whole(dispatches, "verification.max_dispatches")
    if dispatches > FLOORS["max_dispatches"]:
        _shape("verification.max_dispatches",
               "%r is more than the shipped %r"
               % (dispatches, FLOORS["max_dispatches"]))
    verification["max_dispatches"] = dispatches

    if "lanes" in verification:
        lanes = verification["lanes"]
        _text_list(lanes, "verification.lanes")
        unknown = sorted(set(lanes) - set(decisions.LANES))
        if unknown:
            _shape("verification.lanes",
                   "%s is not a lane of the plan (%s)"
                   % (unknown, list(decisions.LANES)))

    # A config that sizes a dispatch must size a stack that nests
    # (timeout_stack is the one timeout authority).
    sized = [name for name in ("dispatch_timeout_s", "grace_s")
             if name in verification]
    if sized and len(sized) != 2:
        _shape("verification", "dispatch_timeout_s and grace_s go together")
    if sized:
        timeout_s = _number(verification["dispatch_timeout_s"],
                            "verification.dispatch_timeout_s")
        grace_s = _number(verification["grace_s"], "verification.grace_s")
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
        # A11: the appearance of permission is not permission — the profile
        # that holds the issue-edit scope is named, or nothing is published.
        if profile is None:
            _shape("publish.credential_profile",
                   "required when auto_publish_generated is true: the profile "
                   "that holds the issue-edit scope")
        _text(profile, "publish.credential_profile")
    elif profile is not None:
        _text(profile, "publish.credential_profile")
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
        _shape("settings.release_refs", "must be a list of ref names or patterns")
    for ref in refs:
        if not isinstance(ref, str) or not ref.strip():
            _shape("settings.release_refs", "%r is not a ref name" % (ref,))
        if any(char.isspace() for char in ref) or ref != ref.strip():
            # a ref name carries no space: a pattern with one matches nothing and
            # would leave a branch unread in silence
            _shape("settings.release_refs", "%r is not a ref name or pattern"
                   % (ref,))
    if len(set(refs)) != len(refs):
        _shape("settings.release_refs", "a ref is named twice")
    settings["release_refs"] = list(refs)
    return settings


def validate(config):
    """Validate one project config and return it with the defaults filled in."""
    config = _object(config, "config")
    _keys(config, TOP_KEYS, "config")
    if config.get("schema") != SCHEMA:
        _shape("schema", "must be %r, got %r" % (SCHEMA, config.get("schema")))
    if "project_id" not in config:
        _shape("project_id", "required (CFG-1)")
    project_id = _text(config["project_id"], "project_id")

    tracker = _tracker(config)
    code = _code(config)
    selection = _selection(config)
    plan_home = _plan_home(config)
    verification = _verification(config)
    publish = _publish(config)
    settings = _settings(config)
    policy = _section(config, "policy")

    if "data_policy" not in config:
        _shape("data_policy", "required (CFG-1, STO-7)")
    # One validator, not two: the config and an outbound write read the same
    # object through the same call (STO-7).
    data_policy = ifc.validate_data_policy(copy.deepcopy(config["data_policy"]))

    normalised = copy.deepcopy(config)
    normalised.update({"schema": SCHEMA, "project_id": project_id,
                       "tracker": tracker, "code": code, "selection": selection,
                       "plan_home": plan_home, "verification": verification,
                       "publish": publish, "settings": settings,
                       "policy": policy, "data_policy": data_policy})
    return normalised


def load(path, is_windows=None):
    """Read one config file through `gate_base` and validate it.

    An empty, missing or unreadable file is `gate_base.InputRefused` with its
    counts (CTL-2): a config that cannot be read never reads as an empty
    project.
    """
    return validate(gate_base.read_json_file(path, name="config",
                                             is_windows=is_windows))


def blocks_link(config):
    """A24: the link that means "must be complete first"."""
    return config["tracker"].get("blocks_link") or DEFAULT_BLOCKS_LINK


def publish_surfaces(config):
    """What may be published, from the one validated `data_policy.publish`."""
    return frozenset(config["data_policy"].get("publish", {}).get("surfaces", ()))


def may_publish(config, surface):
    """Whether the project's policy opens this outbound surface at all."""
    return surface in publish_surfaces(config)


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
        return 1
    except ifc.InterfaceRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "field": exc.call, "detail": exc.detail}, indent=2))
        return 1
    report = dict(config)
    report["ok"] = True
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
