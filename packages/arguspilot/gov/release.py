#!/usr/bin/env python3
"""release — the installed release, compared with its own manifest (S7a P1).

STO-1 R21/R22 says what this module answers each tick: the release files (code,
interpreter, venv) sit in one locked directory per release, with a manifest of
their hashes and of the revision they were installed from, and at start and on
each tick the installed files are compared with that manifest and the manifest's
revision with the revision authorized for the phase.

  * a **changed or unreadable** file is not a pass: dispatch stops and the tick
    pages (the caller does that; this module reports it);
  * a revision **other than the authorized one** is refused at start;
  * the compare records **the time it took**, measured with a monotonic clock and
    stored as whole nanoseconds beside the seconds (`0` can then never be read as
    "measured" — a zero is a clock that did not run, not a fast disk);
  * the counts are CTL-2's: found, read and failed; `read < found` is a failure.
    An empty manifest is a failure, never "nothing to compare".

The manifest is written by the installer (P6) and read here; its shape is
`schema.bvh.release.manifest/1`:

    {"schema": "bvh.release.manifest/1", "revision": "<40-hex or tag>",
     "installed_at": "<zoned UTC>", "source": "<what was exported>",
     "files": {"core/state_commands.py": "<sha256>", ...}}

The authorized revision is a one-line JSON file, `{"revision": "..."}`; the
installer points the scheduled task at the release whose revision this file
names (plan 4.3a item 4).

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import NamedTuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402

INTERFACE = "Release"
SCHEMA = "bvh.release.manifest/1"
RELEASE_MANIFEST = "release-manifest.json"
REQUIRED = ("schema", "revision", "installed_at", "source", "files")
UTC_FORMAT = clock.UTC     # the one format, kept for callers of the older name
CHUNK = 64 * 1024


class ReleaseRefused(RuntimeError):
    """A manifest, a tree or an authorization this module will not read as one."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Comparison(NamedTuple):
    """One compare: what it saw, how long it took, and when it ran."""

    revision: str
    ok: bool
    changed: tuple
    missing: tuple
    failed: tuple
    counts: dict
    elapsed_ns: int
    at: str
    extra: tuple = ()
    seen: tuple = ()
    inside: bool = True

    def as_dict(self):
        return {"revision": self.revision, "ok": self.ok,
                "changed": list(self.changed), "missing": list(self.missing),
                "failed": list(self.failed), "extra": list(self.extra),
                "counts": dict(self.counts), "elapsed_ns": int(self.elapsed_ns),
                "at": self.at, "inside": self.inside}


def utc_now(at=None):
    """The one stored spelling of a time — `gov/clock.py`'s, not a second one."""
    return clock.now(at)


def _text(value, call, name, required=True):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ReleaseRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
        return None
    if not isinstance(value, str):
        raise ReleaseRefused(call, ifc.ARGUMENT_MISSING,
                             "%s is not text" % name)
    return value


def _absolute(value, call, name):
    text = _text(value, call, name)
    if not os.path.isabs(text):
        raise ReleaseRefused(call, ifc.ARGUMENT_MISSING,
                             "%s %r is not an absolute path" % (name, text))
    return text


def read_manifest(path):
    """The manifest, or a refusal naming the file — never an empty one."""
    path = Path(_absolute(path, "read_manifest", "the manifest"))
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseRefused(
            "read_manifest", ifc.SCHEMA_REFUSED,
            "%s cannot be read (%s)" % (path, type(exc).__name__)) from None
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ReleaseRefused(
            "read_manifest", ifc.SCHEMA_REFUSED,
            "%s is not JSON (%s)" % (path, type(exc).__name__)) from None
    return check_manifest(body, path)


def check_manifest(body, path="the manifest"):
    """The shape, checked field by field; a wrong one refuses by name."""
    if not isinstance(body, dict):
        raise ReleaseRefused("read_manifest", ifc.SCHEMA_REFUSED,
                             "%s is not an object" % (path,))
    missing = [name for name in REQUIRED if name not in body]
    if missing:
        raise ReleaseRefused("read_manifest", ifc.SCHEMA_REFUSED,
                             "%s has no %s" % (path, ", ".join(missing)))
    if body["schema"] != SCHEMA:
        raise ReleaseRefused("read_manifest", ifc.SCHEMA_REFUSED,
                             "%s names schema %r, not %r"
                             % (path, body["schema"], SCHEMA))
    _text(body["revision"], "read_manifest", "the revision")
    _text(body["installed_at"], "read_manifest", "installed_at")
    if "revision_name" in body:
        # r41: free words beside the sha; optional, so an old manifest reads as
        # it did. It is never a decision -- the sha is the one authority.
        _text(body["revision_name"], "read_manifest", "revision_name")
    _text(body["source"], "read_manifest", "source")
    files = body["files"]
    if not isinstance(files, dict) or not files:
        raise ReleaseRefused(
            "read_manifest", ifc.SCHEMA_REFUSED,
            "%s names no files; an empty manifest compares nothing and is not a "
            "pass" % (path,))
    for name, digest in files.items():
        if not isinstance(name, str) or not name.strip():
            raise ReleaseRefused("read_manifest", ifc.SCHEMA_REFUSED,
                                 "%s has a file name that is not text" % (path,))
        if os.path.isabs(name) or ".." in Path(name).parts:
            raise ReleaseRefused(
                "read_manifest", ifc.SCHEMA_REFUSED,
                "%s names %r, which is not a path inside the release"
                % (path, name))
        if not isinstance(digest, str) or len(digest) != 64:
            raise ReleaseRefused(
                "read_manifest", ifc.SCHEMA_REFUSED,
                "%s names %r with a hash that is not a sha256" % (path, name))
    return body


def long_path(path):
    """The one spelling of a path this module opens (R1, S7a-C's finding).

    A full release carries paths over 260 characters (a nested package tree
    reaches it at once), and the runtime's own `open` refuses them unless the
    path is spelled `\\?\`-prefixed and absolute. One function, used by every
    read in this module: a release is hashed, and its extras walked, through it.
    A path that is already resolved, relative, or not on Windows is handed back
    unchanged — the prefix is a Windows spelling, not a policy.
    """
    text = str(path)
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    if not os.path.isabs(text):
        return text
    return "\\\\?\\" + text


def sha256_of(path):
    """One file's hash, read in chunks; an unreadable file refuses."""
    digest = hashlib.sha256()
    with open(long_path(path), "rb") as stream:
        while True:
            block = stream.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def release_folder(manifest_path):
    """The folder a manifest governs: its own directory."""
    return os.path.dirname(_absolute(manifest_path, "release_folder",
                                     "the manifest"))


def compare(manifest, root, at=None, running=None):
    """Compare the files under `root` with the manifest; record how long it took.

    The time is taken around the reads with `time.perf_counter_ns`, so it is a
    measured duration and not a wall-clock subtraction that a clock jump can make
    zero. An **extra** file under the release folder is named as well: a locked
    folder holds only what was installed, so an extra one means the folder is not
    the one the manifest describes. `running` is the folder the running code lies
    in; `inside` is True only when that folder lies **inside** this one (or is
    it), both resolved with 8.3 names and case aside (W11). A full release copy
    that runs from itself is therefore inside; a code tree run from outside the
    release says so, and the draft's `installed` check reads that.
    Nothing here decides what to do about a difference: the tick does.
    """
    body = check_manifest(manifest)
    root = Path(_absolute(root, "compare", "the release folder"))
    if not root.is_dir():
        raise ReleaseRefused("compare", ifc.ARGUMENT_MISSING,
                             "%s is not a folder" % (root,))
    counts = {"found": 0, "read": 0, "failed": 0}
    changed, missing, failed, seen = [], [], [], []
    started = time.perf_counter_ns()
    for name in sorted(body["files"]):
        counts["found"] += 1
        path = root / name
        try:
            actual = sha256_of(path)
        except OSError as exc:
            counts["failed"] += 1
            if isinstance(exc, FileNotFoundError):
                missing.append(name)
            else:
                failed.append("%s (%s)" % (name, type(exc).__name__))
            continue
        counts["read"] += 1
        seen.append((name, actual))
        if actual != body["files"][name]:
            changed.append(name)
    extra = _extra(body["files"], root, ignore=(os.path.basename(str(
        manifest_path_of(manifest))),))
    elapsed = time.perf_counter_ns() - started
    inside = True
    if running is not None:
        inside = _inside(running, root)
    ok = (counts["failed"] == 0 and counts["read"] == counts["found"]
          and not changed and not missing and not extra)
    return Comparison(str(body["revision"]), ok, tuple(changed),
                      tuple(missing), tuple(failed), counts, int(elapsed),
                      utc_now(at), tuple(extra), tuple(seen), bool(inside))


def manifest_path_of(manifest):
    """The manifest's own name, from the body's `source`-side field when known."""
    return manifest.get("path") or RELEASE_MANIFEST


#: A full release is a whole tree (3,000 files and up); the walk is bounded so
#: a wrong root cannot run for ever, and the bound is far above any real release.
EXTRA_CAP = 50_000


def _extra(manifest_files, root, cap=EXTRA_CAP, ignore=()):
    """Files under the release folder the manifest does not name, sorted."""
    named = {name.replace("\\", "/") for name in manifest_files}
    found, seen = [], 0
    # the walk goes through the one long-path spelling, and the name is cut
    # against that same spelling: `relpath` cannot mix `\\?\` with a plain root
    walked = long_path(root)
    prefix = walked.rstrip(os.sep) + os.sep
    for base, dirs, files in os.walk(walked):
        dirs.sort()
        for name in sorted(files):
            seen += 1
            if seen > cap:
                return found + ["... more than %d files" % cap]
            full = os.path.join(base, name)
            if full.startswith(prefix):
                rel = full[len(prefix):]
            else:
                rel = os.path.relpath(full, str(root))
            rel = rel.replace("\\", "/")
            if rel in ignore:
                continue
            if rel not in named:
                found.append(rel)
    return found


def _inside(one, root):
    """True when `one` lies inside `root` (or is it), 8.3 and case aside (W11)."""
    try:
        path = os.path.normcase(os.path.realpath(os.path.abspath(str(one))))
        base = os.path.normcase(os.path.realpath(os.path.abspath(str(root))))
    except OSError:
        return False
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


def _same_folder(one, other):
    """Two spellings of one folder: resolved, 8.3 names and case aside."""
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(str(one)))) == \
            os.path.normcase(os.path.realpath(os.path.abspath(str(other))))
    except OSError:
        return False


def read_authorized(path):
    """The revision the phase is authorized to run, from its one-line file."""
    path = Path(_absolute(path, "read_authorized", "the authorized file"))
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReleaseRefused(
            "read_authorized", ifc.SCHEMA_REFUSED,
            "%s cannot be read (%s)" % (path, type(exc).__name__)) from None
    except ValueError as exc:
        raise ReleaseRefused(
            "read_authorized", ifc.SCHEMA_REFUSED,
            "%s is not JSON (%s)" % (path, type(exc).__name__)) from None
    return authorized_revision(body, path)


def authorized_revision(body, path="the authorized file"):
    if not isinstance(body, dict) or "revision" not in body:
        raise ReleaseRefused("read_authorized", ifc.SCHEMA_REFUSED,
                             "%s names no revision" % (path,))
    return _text(body["revision"], "read_authorized", "the revision")


def authorize(comparison, authorized):
    """Refuse a release whose revision is not the authorized one (start only).

    A tag is compared exactly: the plan's R21 makes the phase's authorized
    revision one value, and a near match is a different revision.
    """
    authorized = _text(authorized, "authorize", "the authorized revision")
    if comparison.revision != authorized:
        raise ReleaseRefused(
            "authorize", ifc.POLICY_REFUSED,
            "the installed release is %r; the authorized revision is %r, so "
            "this governor does not start" % (comparison.revision, authorized))
    return comparison
