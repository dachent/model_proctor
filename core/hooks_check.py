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
    **whole hooks folder is copied** (a hook that sources a sibling works), every
    `GIT_*` variable is removed and `HOME`, `USERPROFILE`, `XDG_CONFIG_HOME`, the
    global config and the system config point at the throwaway folder, so the hook
    reaches neither the target repository nor the user's configuration. The hook
    must refuse the seeded file (`hook_did_not_refuse`) and pass the clean one
    (`hook_refused_clean`); the timeout is injectable and a hook that hangs is
    killed with its whole process tree (`probe_timeout`).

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


def _git(argv, cwd=None, timeout=PROBE_TIMEOUT, env=None):
    try:
        return subprocess.run(["git", *argv], cwd=cwd, capture_output=True,
                              text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HookRefused("git_unavailable", f"{type(exc).__name__}: {exc}")


JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


def _join_job(process):
    """Put the running process in a kill-on-close job (best effort)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return
        info = ctypes.create_string_buffer(144)
        ctypes.c_uint32.from_buffer(info, 16).value = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if kernel32.SetInformationJobObject(
                job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, info, 144):
            kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle)))
        process._bvh_job = job
    except Exception:
        return


def _job_kill_tree(process):
    """Put the process in a job whose close kills the whole tree.

    `taskkill /T` misses grandchildren whose parent has already exited; a job
    object keeps them all in one place, and closing it (or terminating it) ends
    every one of them.
    """
    if os.name != "nt":
        return False
    job = getattr(process, "_bvh_job", None)
    if not job:
        return False
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # Terminating the job ends every process in it, the hook's children too.
        kernel32.TerminateJobObject(job, 1)
        process.wait(timeout=60)
        kernel32.CloseHandle(job)
        return True
    except Exception:
        return False


def _kill_tree(process):
    if _job_kill_tree(process):
        return
    if process.poll() is not None:
        # It ended on its own: its number may already belong to a new process,
        # and `taskkill /T` would kill that one's tree instead.
        return
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                       capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        process.kill()


def _git_tree(argv, cwd, timeout=PROBE_TIMEOUT, env=None):
    """Run git so a hang kills the hook's whole tree, not the check."""
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP
    try:
        process = subprocess.Popen(["git", *argv], cwd=cwd, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=env, **kwargs)
    except OSError as exc:
        raise HookRefused("git_unavailable", f"{type(exc).__name__}: {exc}")
    _join_job(process)
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(process)
        return None, "", "", "timeout"
    return process.returncode, out or "", err or "", None


def _clean_env():
    """Our own environment without GIT_*: git reads the target, not a hint."""
    return _without_git()


def read_config(repo):
    """(path, origin, default_dir, code) from git's own answers."""
    repo = os.path.abspath(repo)
    has_git = os.path.exists(os.path.join(repo, ".git"))
    run = _git(["rev-parse", "--git-dir"], cwd=repo, env=_clean_env())
    if run.returncode != 0:
        # A directory with a .git entry is a repository whose configuration git
        # cannot read; one without is not a repository at all.
        return (None, None, None,
                "config_unreadable" if has_git else "repo_not_a_repository")
    run = _git(["config", "--show-origin", "--get", "core.hooksPath"], cwd=repo,
               env=_clean_env())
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
    run = _git(["rev-parse", "--git-path", "hooks"], cwd=repo, env=_clean_env())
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


#: Codes that mean "there is no repository here", so there is no hook to be inert.
#: A caller decides whether that is a refusal; `check` always answers with the code.
NO_REPOSITORY = ("repo_not_a_repository",)


def require(repo, hook="pre-push", allow=()):
    """`check`, as a gate: a code outside `allow` raises, the report returns.

    CTL-4 is checked at a start and before a push (plan 5 #31); both callers need
    the same shape — a broken or missing hook is a refusal that names its code,
    never a report that reads as a pass. `allow` is how a caller says a code it
    has its own honest answer for (`NO_REPOSITORY`, for a tree that is not a
    repository at all) is recorded rather than refused.
    """
    report = check(repo, hook=hook)
    if report.code is not None and report.code not in tuple(allow or ()):
        raise HookRefused(report.code,
                          "%s: %s" % (report.repo, report.detail or report.code))
    return report


def _without_git(environ=None):
    """A copy of the environment with every GIT_* variable gone.

    A fixed list of names was not enough: `GIT_CONFIG_COUNT` with its
    `GIT_CONFIG_KEY_<n>`/`GIT_CONFIG_VALUE_<n>` pairs, `GIT_CONFIG_PARAMETERS` and
    `GIT_CONFIG_SYSTEM` all reach git too, so the whole prefix goes.
    """
    env = dict(os.environ if environ is None else environ)
    for key in [key for key in env if key.upper().startswith("GIT_")]:
        env.pop(key, None)
    return env


def _probe_env(area, config):
    """A hook sees this throwaway folder and no other repository or config."""
    env = _without_git()
    env["HOME"] = area
    env["USERPROFILE"] = area
    # A hook that starts PowerShell keeps its module cache under LOCALAPPDATA;
    # with none it writes `Microsoft\Windows\PowerShell` beside its working
    # directory. Both point into the throwaway area, which is removed after.
    env["LOCALAPPDATA"] = os.path.join(area, "localappdata")
    env["APPDATA"] = os.path.join(area, "appdata")
    env["XDG_CONFIG_HOME"] = os.path.join(area, "xdg")
    env["GIT_CONFIG_GLOBAL"] = config
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    for key in ("LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME"):
        os.makedirs(env[key], exist_ok=True)
    return env


def probe(repo, hook, seeded, clean, timeout=None):
    """Run the hook in a throwaway repository over one seeded and one clean file.

    The whole hooks folder is copied, so a hook that sources a sibling still
    works; the environment is stripped of every GIT_* variable and points HOME,
    USERPROFILE and the global/system config at the throwaway folder, so the hook
    cannot reach the target repository or the user's configuration. The timeout is
    injectable and kills the hook's whole tree.
    """
    if not seeded or not clean:
        raise HookRefused("probe_flag_missing",
                          "a probe needs --probe-seeded and --probe-clean")
    limit = PROBE_TIMEOUT if timeout is None else timeout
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
        config = os.path.join(area, "gitconfig")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write("")
        # Every git call below, `git init` included, runs in the cleaned
        # environment: with GIT_DIR set in ours, `git init` would re-initialise
        # the repository that variable names.
        env = _probe_env(area, config)
        run = _git(["init", "-q", area], env=env)
        if run.returncode != 0:
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="probe_area_failed",
                          detail=(run.stdout + run.stderr).strip()[-300:])
        hooks = os.path.join(area, ".git", "hooks")
        shutil.rmtree(hooks, ignore_errors=True)
        shutil.copytree(report.hooks_dir, hooks)
        bad = os.path.join(area, "seeded.txt")
        good = os.path.join(area, "clean.txt")
        for source, target in ((seeded, bad), (clean, good)):
            with open(source, encoding="utf-8", errors="replace") as handle:
                with open(target, "w", encoding="utf-8") as out:
                    out.write(handle.read())
        seeded_code, _out, _err, problem = _git_tree(
            ["-c", f"core.hooksPath={hooks}", "hook", "run", hook,
             f"--to-stdin={bad}"], cwd=area, timeout=limit, env=env)
        if problem == "timeout":
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file, code="probe_timeout",
                          detail=f"the hook ran longer than {limit}s and was killed "
                                 f"with its tree")
        if seeded_code == 0:
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="hook_did_not_refuse",
                          detail="the seeded file was accepted by the hook")
        clean_code, out, err, problem = _git_tree(
            ["-c", f"core.hooksPath={hooks}", "hook", "run", hook,
             f"--to-stdin={good}"], cwd=area, timeout=limit, env=env)
        if problem == "timeout":
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file, code="probe_timeout",
                          detail=f"the hook ran longer than {limit}s and was killed "
                                 f"with its tree")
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
