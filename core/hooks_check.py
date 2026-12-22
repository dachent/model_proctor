#!/usr/bin/env python3
"""hooks_check — an unset hooksPath is refused, and the hook is shown to refuse.

CTL-4 (5 #31; 5 #7): git hooks and sensitive-data scans were silently disabled
(one pre-push hook inert for ~14 h). Every answer here is git's own, because a
repository's effective configuration is not the file `.git/config`:

  * the repository is asked with `git rev-parse --git-dir`, so a `.git` **file**
    (a worktree), a separate git dir (this workstation's central layout) and an
    environment override are all read correctly;
  * the hooks path is `git config --show-origin --get core.hooksPath`, so
    `include.path`, `includeIf`, `--worktree` configuration and the global config
    are all honoured; **unset** is `hooks_path_unset`, a config git cannot read is
    `config_unreadable` — never "unset", never "allowed";
  * with no configured path the directory is `git rev-parse --git-path hooks`;
  * the directory must exist, be a directory, and hold a hook that is more than
    whitespace and a shebang (`hook_empty`);
  * `probe()` needs **both** a seeded and a clean file (`probe_flag_missing`) and
    runs the hook in a **throwaway repository**, never inside the target: the
    hook's own relative writes land there and are deleted. The hook must refuse
    the seeded file (`hook_did_not_refuse`) and pass the clean one
    (`hook_refused_clean`); a hook that hangs is killed with its whole process
    tree (`probe_timeout`).

Stdlib only, Python 3.10.

CLI:
  python core/hooks_check.py --repo . [--hook pre-push]
  python core/hooks_check.py --repo . --hook pre-commit --probe-seeded bad.txt --probe-clean ok.txt
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-4-hooks-path-unset",
    "ctl-4-hook-missing",
    "ctl-4-config-unreadable",
    "ctl-4-hook-did-not-refuse",
    "ctl-4-hook-refused-clean",
    "ctl-4-hook-empty",
    "ctl-4-probe-flag-missing",
    "ctl-4-include-not-read",
)

PROBE_TIMEOUT = 120
CREATE_NEW_PROCESS_GROUP = 0x00000200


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
    hooks_origin: str = None
    hooks_dir: str = None
    hook_file: str = None
    code: str = None
    detail: str = ""

    @property
    def ok(self):
        return self.code is None

    def as_dict(self):
        return {"ok": self.ok, "repo": self.repo, "hook": self.hook,
                "hooks_path": self.hooks_path, "hooks_origin": self.hooks_origin,
                "hooks_dir": self.hooks_dir, "hook_file": self.hook_file,
                "code": self.code, "detail": self.detail}


def _git(argv, cwd=None, timeout=PROBE_TIMEOUT):
    try:
        return subprocess.run(["git", *argv], cwd=cwd, capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HookRefused("git_unavailable", f"{type(exc).__name__}: {exc}")


def _kill_tree(process):
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                       capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        process.kill()


def _git_tree(argv, cwd, timeout=PROBE_TIMEOUT):
    """Run git so a hang kills the hook's whole tree, not the check."""
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP
    try:
        process = subprocess.Popen(["git", *argv], cwd=cwd, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   **kwargs)
    except OSError as exc:
        raise HookRefused("git_unavailable", f"{type(exc).__name__}: {exc}")
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(process)
        return None, "", "", "timeout"
    return process.returncode, out or "", err or "", None


def read_config(repo):
    """(path, origin, default_dir, code) from git's own answers."""
    repo = os.path.abspath(repo)
    has_git = os.path.exists(os.path.join(repo, ".git"))
    run = _git(["rev-parse", "--git-dir"], cwd=repo)
    if run.returncode != 0:
        # A directory with a .git entry is a repository whose configuration git
        # cannot read; one without is not a repository at all.
        return (None, None, None,
                "config_unreadable" if has_git else "repo_not_a_repository")
    run = _git(["config", "--show-origin", "--get", "core.hooksPath"], cwd=repo)
    if run.returncode == 0:
        raw = (run.stdout or "").strip()
        # --show-origin prints "<origin>\t<value>"; the origin names the file that
        # answered (an include, the worktree config or the global config).
        origin, _sep, value = raw.partition("\t")
        origin = origin.strip() or None
        value = value.strip()
        if not value:
            return None, None, None, "hooks_path_unset"
        return value, origin, _default_hooks_dir(repo), None
    if run.returncode == 1:
        return None, None, _default_hooks_dir(repo), "hooks_path_unset"
    return None, None, None, "config_unreadable"


def _default_hooks_dir(repo):
    run = _git(["rev-parse", "--git-path", "hooks"], cwd=repo)
    if run.returncode != 0:
        return None
    path = (run.stdout or "").strip()
    if not path:
        return None
    return path if os.path.isabs(path) else os.path.join(os.path.abspath(repo), path)


def resolve_hooks_dir(repo, value, default):
    if not value:
        return default
    if os.path.isabs(value):
        return value
    return os.path.join(os.path.abspath(repo), *value.replace("\\", "/").split("/"))


def check(repo, hook="pre-push"):
    """The state of one hook: configured, present, non-empty, or a code."""
    repo = os.path.abspath(repo)
    value, origin, default, code = read_config(repo)
    if code is not None:
        return Report(repo, hook, hooks_path=value, hooks_origin=origin, code=code,
                      detail="git's own configuration cannot be trusted")
    hooks_dir = resolve_hooks_dir(repo, value, default)
    if not hooks_dir:
        return Report(repo, hook, hooks_path=value, hooks_origin=origin,
                      code="hooks_dir_missing", detail="git names no hooks path")
    if not os.path.exists(hooks_dir):
        return Report(repo, hook, hooks_path=value, hooks_origin=origin,
                      hooks_dir=hooks_dir, code="hooks_dir_missing",
                      detail=f"{hooks_dir} does not exist")
    if not os.path.isdir(hooks_dir):
        return Report(repo, hook, hooks_path=value, hooks_origin=origin,
                      hooks_dir=hooks_dir, code="hooks_dir_not_a_dir",
                      detail=f"{hooks_dir} is a file")
    hook_file = os.path.join(hooks_dir, hook)
    if not os.path.isfile(hook_file):
        return Report(repo, hook, hooks_path=value, hooks_origin=origin,
                      hooks_dir=hooks_dir, code="hook_missing",
                      detail=f"{hook} is not installed")
    with open(hook_file, encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    commands = [line for line in text.splitlines()
                if line.strip() and not line.strip().startswith("#")
                and not line.strip().startswith("#!")]
    if not commands:
        return Report(repo, hook, hooks_path=value, hooks_origin=origin,
                      hooks_dir=hooks_dir, hook_file=hook_file, code="hook_empty",
                      detail=f"{hook} holds no command")
    return Report(repo, hook, hooks_path=value, hooks_origin=origin,
                  hooks_dir=hooks_dir, hook_file=hook_file)


def probe(repo, hook, seeded, clean):
    """Run the hook in a throwaway repository over one seeded and one clean file."""
    if not seeded or not clean:
        raise HookRefused("probe_flag_missing",
                          "a probe needs --probe-seeded and --probe-clean")
    report = check(repo, hook=hook)
    if not report.ok:
        return report
    for path in (seeded, clean):
        if not os.path.isfile(path):
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="probe_missing_file", detail=f"{path} does not exist")
    area = tempfile.mkdtemp(prefix="bvh-hook-probe-")
    try:
        run = _git(["init", "-q", area])
        if run.returncode != 0:
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="probe_area_failed",
                          detail=(run.stdout + run.stderr).strip()[-300:])
        hooks = os.path.join(area, ".git", "hooks")
        os.makedirs(hooks, exist_ok=True)
        # The hook is executed from the throwaway repository, never from the
        # target: its relative writes land here and are deleted with the area.
        copy = os.path.join(hooks, hook)
        shutil.copyfile(report.hook_file, copy)
        bad = os.path.join(area, "seeded.txt")
        good = os.path.join(area, "clean.txt")
        with open(seeded, encoding="utf-8", errors="replace") as source:
            with open(bad, "w", encoding="utf-8") as target:
                target.write(source.read())
        with open(clean, encoding="utf-8", errors="replace") as source:
            with open(good, "w", encoding="utf-8") as target:
                target.write(source.read())
        seeded_code, _out, _err, problem = _git_tree(
            ["-c", f"core.hooksPath={hooks}", "hook", "run", hook,
             f"--to-stdin={bad}"], cwd=area)
        if problem == "timeout":
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file, code="probe_timeout",
                          detail=f"the hook ran longer than {PROBE_TIMEOUT}s and was "
                                 f"killed with its tree")
        if seeded_code == 0:
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="hook_did_not_refuse",
                          detail="the seeded file was accepted by the hook")
        clean_code, out, err, problem = _git_tree(
            ["-c", f"core.hooksPath={hooks}", "hook", "run", hook,
             f"--to-stdin={good}"], cwd=area)
        if problem == "timeout":
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file, code="probe_timeout",
                          detail=f"the hook ran longer than {PROBE_TIMEOUT}s and was "
                                 f"killed with its tree")
        if clean_code != 0:
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="hook_refused_clean",
                          detail=(out + err).strip()[-300:])
        return report
    finally:
        shutil.rmtree(area, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the hook configuration.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--hook", default="pre-push")
    parser.add_argument("--probe-seeded", default=None)
    parser.add_argument("--probe-clean", default=None)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        if args.probe_seeded or args.probe_clean:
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
