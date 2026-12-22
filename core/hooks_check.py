#!/usr/bin/env python3
"""hooks_check — an unset hooksPath is refused, and the hook is shown to refuse.

CTL-4 (5 #31; 5 #7): git hooks and sensitive-data scans were silently disabled
(one pre-push hook inert for ~14 h). The check reads the repository's own
configuration and refuses rather than assuming:

  * `core.hooksPath` **unset** is `hooks_path_unset`: git then uses
    `.git/hooks`, which nothing installs into, so "no hook" would read as "no
    findings". The plan's AT is exactly this refusal;
  * a config that cannot be read is `config_unreadable` — never "unset", never
    "allowed";
  * the configured directory must exist (`hooks_dir_missing`), be a directory
    (`hooks_dir_not_a_dir`), and hold a non-empty hook (`hook_missing`,
    `hook_empty`);
  * `probe()` runs the hook itself through `git hook run` with a seeded file and
    a clean file: the hook must refuse the seeded one (`hook_did_not_refuse`) and
    pass the clean one (`hook_refused_clean`). That is the "seeded bad commit is
    refused" half, on a fixture repository; on this machine the real hook is the
    S7a installer's, so the check reports what it finds and never installs.

The config is read with `git config --file`, so the answer is git's own. A
relative `core.hooksPath` is resolved against the repository, as git resolves it.

Stdlib only, Python 3.10.

CLI:
  python core/hooks_check.py --repo . [--hook pre-push]
  python core/hooks_check.py --repo . --hook pre-commit --probe-seeded bad.txt --probe-clean ok.txt
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-4-hooks-path-unset",
    "ctl-4-hook-missing",
    "ctl-4-config-unreadable",
    "ctl-4-hook-did-not-refuse",
    "ctl-4-hook-refused-clean",
)

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

DEFAULT_HOOKS = ".git/hooks"


class HookRefused(RuntimeError):
    """The hook state cannot be trusted."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


@dataclass(frozen=True)
class Report:
    repo: str
    hook: str
    hooks_path: str = None
    hooks_dir: str = None
    hook_file: str = None
    code: str = None
    detail: str = ""

    @property
    def ok(self):
        return self.code is None

    def as_dict(self):
        return {"ok": self.ok, "repo": self.repo, "hook": self.hook,
                "hooks_path": self.hooks_path, "hooks_dir": self.hooks_dir,
                "hook_file": self.hook_file, "code": self.code,
                "detail": self.detail}


def _git(argv, cwd=None):
    try:
        return subprocess.run(["git", *argv], cwd=cwd, capture_output=True,
                              text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HookRefused("git_unavailable", f"{type(exc).__name__}: {exc}")


def read_config(repo):
    """The configured core.hooksPath, or (None, code) when it cannot be read."""
    config = os.path.join(os.path.abspath(repo), ".git", "config")
    if not os.path.isfile(config):
        return None, "repo_not_a_repository"
    run = _git(["config", "--file", config, "--get", "core.hooksPath"])
    if run.returncode == 0:
        value = (run.stdout or "").strip()
        return (value or None), (None if value else "hooks_path_unset")
    if run.returncode == 1:
        return None, "hooks_path_unset"
    return None, "config_unreadable"


def resolve_hooks_dir(repo, value):
    if not value:
        return os.path.join(os.path.abspath(repo), *DEFAULT_HOOKS.split("/"))
    if os.path.isabs(value):
        return value
    return os.path.join(os.path.abspath(repo), *value.replace("\\", "/").split("/"))


def check(repo, hook="pre-push"):
    """The state of one hook: configured, present and non-empty, or a code."""
    repo = os.path.abspath(repo)
    value, code = read_config(repo)
    if code is not None:
        return Report(repo, hook, hooks_path=value, code=code,
                      detail="the hook configuration cannot be trusted")
    hooks_dir = resolve_hooks_dir(repo, value)
    if not os.path.exists(hooks_dir):
        return Report(repo, hook, hooks_path=value, hooks_dir=hooks_dir,
                      code="hooks_dir_missing",
                      detail=f"{hooks_dir} does not exist")
    if not os.path.isdir(hooks_dir):
        return Report(repo, hook, hooks_path=value, hooks_dir=hooks_dir,
                      code="hooks_dir_not_a_dir", detail=f"{hooks_dir} is a file")
    hook_file = os.path.join(hooks_dir, hook)
    if not os.path.isfile(hook_file):
        return Report(repo, hook, hooks_path=value, hooks_dir=hooks_dir,
                      code="hook_missing", detail=f"{hook} is not installed")
    if os.path.getsize(hook_file) == 0:
        return Report(repo, hook, hooks_path=value, hooks_dir=hooks_dir,
                      hook_file=hook_file, code="hook_empty",
                      detail=f"{hook} is empty")
    return Report(repo, hook, hooks_path=value, hooks_dir=hooks_dir,
                  hook_file=hook_file)


def probe(repo, hook, seeded, clean, hooks_path=None):
    """Run the hook over one seeded and one clean file; it must refuse the first."""
    report = check(repo, hook=hook)
    if not report.ok:
        return report
    for path in (seeded, clean):
        if not os.path.isfile(path):
            return Report(report.repo, hook, report.hooks_path, report.hooks_dir,
                          report.hook_file, code="probe_missing_file",
                          detail=f"{path} does not exist")
    directory = hooks_path or report.hooks_dir
    seeded_run = _git(["-c", f"core.hooksPath={directory}", "hook", "run", hook,
                       f"--to-stdin={seeded}"], cwd=report.repo)
    if seeded_run.returncode == 0:
        return Report(report.repo, hook, report.hooks_path, report.hooks_dir,
                      report.hook_file, code="hook_did_not_refuse",
                      detail="the seeded file was accepted by the hook")
    clean_run = _git(["-c", f"core.hooksPath={directory}", "hook", "run", hook,
                      f"--to-stdin={clean}"], cwd=report.repo)
    if clean_run.returncode != 0:
        return Report(report.repo, hook, report.hooks_path, report.hooks_dir,
                      report.hook_file, code="hook_refused_clean",
                      detail=(clean_run.stdout + clean_run.stderr).strip()[-300:])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the hook configuration.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--hook", default="pre-push")
    parser.add_argument("--probe-seeded", default=None)
    parser.add_argument("--probe-clean", default=None)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        if args.probe_seeded and args.probe_clean:
            report = probe(args.repo, args.hook, args.probe_seeded, args.probe_clean)
        else:
            report = check(args.repo, hook=args.hook)
    except HookRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail},
                         indent=2))
        return 1
    print(json.dumps(report.as_dict(), indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
