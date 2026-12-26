#!/usr/bin/env python3
"""skill_pins — the pinned Superpowers skills a child home gets, per role
(RUN-4, 5.1 R031-R037 row).

RUN-4: "worker child home seeded with pinned Superpowers skills per role;
invocation observed". The pin lives in `versions.lock.json` (`pins.roles` for
the set, `pins.skills` for each skill's SKILL.md hash), so the same reviewed
file that gates launch says what a child may run with.

`seed(home, role, source, pins)` copies each pinned skill directory into
`<home>/skills/<name>/` through a staging directory: every source file is
hashed against the lock *before* anything is placed, a drift refuses with the
skill named, and a failure leaves the home as it was. The record
(`<home>/skills.pins.json`) names the role, the skills, the source and every
skill's hash — the child's own log is not the evidence, the read-back is.

Seeding never writes into the operator's profile: the source is read-only and
the target is the caller's child home.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

PINS_KEY = "pins"
RECORD_NAME = "skills.pins.json"
STAGE_PREFIX = ".skill-pins-stage-"
LOCK_NAME = "versions.lock.json"
DEFAULT_ROLES = ("worker", "verifier")


class PinRefused(RuntimeError):
    """The pin set cannot be seeded; nothing was placed."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def load_lock(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise PinRefused(f"lock_unreadable: {type(exc).__name__}") from None
    except ValueError as exc:
        raise PinRefused(f"lock_invalid_json: {exc}") from None


def shipped_lock_path(here=None):
    """`versions.lock.json` at the repo root, or beside the caller (flat install)."""
    here = Path(here or os.path.dirname(os.path.abspath(__file__)))
    for candidate in (here / LOCK_NAME, here.parent / LOCK_NAME):
        if candidate.is_file():
            return candidate
    return None


def plugin_root(skills_root):
    """The installed Superpowers plugin, derived from the Kimi skills root.

    One place defines it: the seed reads the skills under it and the preflight
    reads its manifest, so the two cannot drift apart.
    """
    return Path(skills_root).parent / "plugins" / "managed" / "superpowers"


def default_source(skills_root):
    """The installed Superpowers skills directory."""
    return plugin_root(skills_root) / "skills"


def manifest_path(skills_root):
    """The installed plugin's `package.json` (its version)."""
    return plugin_root(skills_root) / "package.json"


def tree_sha256(directory):
    """A hash of a whole skill directory: every file's path and bytes.

    The lock used to pin only `SKILL.md` while the seed copied the whole
    directory, so a changed `writing-good-tests.md` was copied unverified. The
    tree hash is what the seed checks before and after the copy.
    """
    directory = Path(directory)
    digest = hashlib.sha256()
    entries = []
    for dirpath, _dirs, names in os.walk(directory):
        for name in names:
            path = Path(dirpath) / name
            rel = str(path.relative_to(directory)).replace(os.sep, "/")
            entries.append((rel, hashlib.sha256(path.read_bytes()).hexdigest()))
    for rel, sha in sorted(entries):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def load_pins(lock):
    pins = lock.get(PINS_KEY) if isinstance(lock, dict) else None
    if not isinstance(pins, dict):
        raise PinRefused("pins_missing: the lock carries no pins table")
    roles = pins.get("roles")
    skills = pins.get("skills")
    if not isinstance(roles, dict) or not isinstance(skills, dict):
        raise PinRefused("pins_invalid: roles and skills are required")
    for skill, entry in skills.items():
        if not isinstance(entry, dict) or not entry.get("sha256"):
            raise PinRefused(f"pins_invalid: {skill} has no sha256")
        if not entry.get("tree_sha256"):
            raise PinRefused(f"pins_invalid: {skill} has no tree_sha256")
    return pins


def role_skills(pins, role):
    names = pins.get("roles", {}).get(role)
    if names is None:
        raise PinRefused(f"role_not_pinned: {role!r} is not in the pin table "
                         f"({sorted(pins.get('roles', {}))})")
    if not names:
        raise PinRefused(f"no_pins_for_role: {role!r} has an empty pin list")
    return list(names)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify_source(source, pins, role):
    """Every pinned skill of the role must exist and match the lock's hash."""
    source = Path(source)
    problems = []
    hashes = {}
    for name in role_skills(pins, role):
        skill_dir = source / name
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.is_file():
            problems.append(f"source_missing:{name}")
            continue
        digest = _sha256(skill_file)
        expected = pins["skills"][name]["sha256"]
        if digest != expected:
            problems.append(f"pin_mismatch:{name}")
            continue
        tree = tree_sha256(skill_dir)
        if tree != pins["skills"][name]["tree_sha256"]:
            problems.append(f"pin_tree_mismatch:{name}")
            continue
        hashes[name] = {"sha256": digest, "tree_sha256": tree}
    return problems, hashes


def seed(home, role, source, pins):
    """Seed `<home>/skills/` with the role's pinned skills; all or nothing."""
    home = Path(home)
    source = Path(source)
    problems, hashes = verify_source(source, pins, role)
    if problems:
        raise PinRefused(", ".join(problems))

    previous = _read_record(home)
    staging = home / (STAGE_PREFIX + uuid.uuid4().hex[:8])
    try:
        staging.mkdir(parents=True)
        for name in role_skills(pins, role):
            shutil.copytree(source / name, staging / name)
        skills_dir = home / "skills"
        skills_dir.mkdir(exist_ok=True)
        # A skill this module seeded before and the new set drops is removed:
        # a reused home must not keep running with an unpinned skill.
        for name in (previous or {}).get("skills", []):
            if name in role_skills(pins, role):
                continue
            stale = skills_dir / name
            if stale.is_dir():
                shutil.rmtree(stale)
        for name in role_skills(pins, role):
            target = skills_dir / name
            if target.is_dir():
                shutil.rmtree(target)
            os.replace(str(staging / name), str(target))
            placed = tree_sha256(target)
            if placed != hashes[name]["tree_sha256"]:
                raise PinRefused(f"copied_tree_mismatch:{name}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    record = {"schema": "bvh.skill-pins/v1", "role": role,
              "skills": role_skills(pins, role), "source": str(source),
              "hashes": hashes}
    (home / RECORD_NAME).write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return record


def _read_record(home):
    try:
        data = json.loads((Path(home) / RECORD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def seed_from_shipped_lock(home, role, source=None, lock_path=None, environ=None):
    """The shipped lock plus the installed plugin, for the delegate and installer.

    `environ` is the caller's own: a run resolves the skills root from the
    environment it was started with, not from whatever the process holds by the
    time the seed runs. The lock is the one the caller names — the run's own
    `--lock` is the file that says what a child may run with.
    """
    path = lock_path or shipped_lock_path()
    if path is None:
        raise PinRefused("lock_missing: no versions.lock.json found")
    pins = load_pins(load_lock(path))
    if source is None:
        import importlib.util
        here = Path(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "_skill_pins_paths", here / "paths.py")
        paths = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(paths)
        source = default_source(paths.get("skills", environ))
    return seed(home, role, source, pins)
