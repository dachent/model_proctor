#!/usr/bin/env python3
"""sandbox — the no-write dry-run sandbox (STO-1).

Plan 3.4 makes `sandbox\\` a D4 ephemeral class, and STO-1 requires that a dry
run writes nothing outside it and makes no remote write at all (the source
project's dry run once opened a real PR and once pushed ~92 MB to cloud
storage). Two guards, both cheap:

  * `Sandbox.path()` places a target under the sandbox root and refuses a
    traversal or an absolute part, so a replay's files land in the sandbox and
    nowhere else;
  * `DryRun.remote_write()` refuses before it calls the adapter, so a comment,
    a PR, a transition, a push or an anchor is never sent. The attempt is
    recorded — the refusal is evidence, the count of remote writes stays 0.

What this does not do: it does not change the credential a replay would use.
The no-write credential is the project's own profile (plan 3.1, P0-a: the
harness provisions none), and the governor's dispatch is what refuses a dry-run
target without one. Stated rather than implied.

Stdlib only, Python 3.10.
"""
import os
from pathlib import Path

REMOTE_KINDS = ("comment", "pr", "transition", "push", "anchor", "merge")


class SandboxRefused(PermissionError):
    """A path or a target that leaves the sandbox."""


class DryRunRefused(RuntimeError):
    """A remote write attempted in a dry run."""

    def __init__(self, kind, target):
        self.kind = kind
        self.target = target
        super().__init__(f"dry_run: refused remote {kind} to {target!r}; "
                         f"a dry run makes no remote write")


class Sandbox(object):
    """A directory a dry run owns; nothing outside it is writable."""

    def __init__(self, root):
        self.root = Path(root)

    def path(self, *parts):
        """The path for `parts` under the sandbox, refusing any escape."""
        target = self.root
        for part in parts:
            text = str(part)
            if not text:
                raise SandboxRefused(f"empty path part in {parts!r}")
            if os.path.isabs(text) or os.path.splitdrive(text)[0]:
                raise SandboxRefused(f"absolute path part {text!r} in a sandbox path")
            if text in (".", "..") or ".." in Path(text).parts:
                raise SandboxRefused(f"traversal part {text!r} in a sandbox path")
            target = target / text
        # realpath, not abspath: a symlinked folder inside the sandbox must not
        # turn a path that lands outside it into an "inside" answer.
        root = os.path.normcase(os.path.realpath(str(self.root)))
        resolved = os.path.normcase(os.path.realpath(str(target)))
        if resolved != root and not resolved.startswith(root + os.sep):
            raise SandboxRefused(f"{target} is outside the sandbox {self.root}")
        return target

    def prepare(self, *parts):
        target = self.path(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def write_file(self, parts, text):
        target = self.prepare(*parts)
        target.write_text(text, encoding="utf-8")
        return target


class DryRun(object):
    """A run that may write under its sandbox and nowhere remote."""

    def __init__(self, sandbox, scanner=None):
        self.sandbox = sandbox
        self.scanner = scanner
        self.attempts = []

    def remote_write(self, kind, adapter, *args, **kwargs):
        """Refuse a remote write before the adapter is called."""
        target = args[0] if args else kwargs.get("target", "")
        self.attempts.append({"kind": kind, "target": target,
                              "outcome": "refused", "reason": "dry_run"})
        raise DryRunRefused(kind, target)

    def remote_writes(self):
        """Every remote write a dry run made, read from its own record.

        The list is derived from `attempts`, not a constant: if a future change
        ever let one through, this reports it instead of hiding it.
        """
        return [attempt for attempt in self.attempts
                if attempt.get("outcome") == "written"]

    def assert_no_remote_writes(self):
        made = self.remote_writes()
        if made:
            raise AssertionError(f"a dry run made remote writes: {made}")
        return True

    def write_file(self, parts, text):
        return self.sandbox.write_file(parts, text)
