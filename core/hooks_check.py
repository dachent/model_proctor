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
  * `probe()` runs the hook in a **real `git push`** and never inside the
    target: one throwaway tree of the project's own HEAD (a detached worktree;
    a fresh tree when the repository has no commit) and a throwaway bare folder,
    with the project's own hooks folder in force (`core.hooksPath`), every `GIT_*`
    variable removed and `HOME`, `USERPROFILE`, `XDG_CONFIG_HOME`, the global and
    the system config pointing at the throwaway folder, so the hook reaches
    neither the target repository nor the user's configuration. A commit carrying
    a synthetic secret assembled at run time must be refused
    (`hook_did_not_refuse`) and a second tree's clean commit must land
    (`hook_refused_clean`: a hook that refuses everything is not calibrated
    either); the timeout is injectable and a hook that hangs is killed with its
    whole process tree (`probe_timeout`). One probe per text kind: keep both
    (`probe_flag_missing`), and only pre-push has a real-push form
    (`probe_hook_unsupported`);
  * `record()` writes the answer once, bound to `fingerprint()` of the hooks
    folder, `.bvh/prepush.json` and the scripts the hook's jobs run;
    `record_problem()` answers whether a passing record names the hook as it
    stands now, by name (`probe_record_missing`, `probe_record_stale`) — the
    launch and the pre-push path read it and never probe, so a push cannot
    recurse into the hook it is checking.

Stdlib only, Python 3.10.

CLI:
  python core/hooks_check.py --repo . [--hook pre-push]
  python core/hooks_check.py --repo . --probe-seeded bad.txt --probe-clean ok.txt
  python core/hooks_check.py --repo . --record [--record-path <file>]
  python core/hooks_check.py --repo . --certify [--record-path <file>]
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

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
    "ctl-4-probe-record-missing",
    "ctl-4-probe-gate-disagrees",
    "ctl-4-record-unwritable",
    "ctl-4-include-not-read",
)

PROBE_TIMEOUT = 120
CREATE_NEW_PROCESS_GROUP = 0x00000200
#: The one hook the real-push probe can run (the clause is the pre-push path).
PROBE_HOOK = "pre-push"
RECORD_SCHEMA = "bvh.hooks-probe/1"


class HookRefused(RuntimeError):
    """The hook state cannot be trusted."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


def synthetic_secret():
    """A secret assembled at run time: no literal in the tree, never the same twice."""
    import secrets
    return "bvh" + secrets.token_hex(18)


def seeded_text():
    """One bad text, two shapes a scanner catches (a caller's own input)."""
    token = synthetic_secret()
    return ("api_key = %s\n"
            "Authorization: Bearer %s\n" % (token, synthetic_secret()))


#: The families the probe's bad texts come from: the project's own scan rules,
#: one candidate each. The *value* is assembled at run time, so a hook cannot
#: look for one text; the *family* is the project's, so a text the gate would
#: allow is never the probe's input.
SHAPE_FAMILIES = (
    ("provider-key-assignment", lambda token: "api_key = %s\n" % token),
    ("bearer-token", lambda token: "Authorization: Bearer %s\n" % token),
    # assembled from parts: this module must not carry a secret shape itself, or
    # a project holding it could never push
    ("private-key-block",
     lambda token: "-----BEGIN " + "RSA PRIVATE KEY-----\n%s\n" % token
     + "-----END " + "RSA PRIVATE KEY-----\n"),
)


HARNESS_KEY = "bvh.harness"
HARNESS_MISSING = "harness_unset"


def engine_home(repo):
    """(folder, code, detail): where the engine the hook runs lives.

    The project's own `core/hooks_check.py` first; else the installed harness the
    project names with `git config bvh.harness` (an absolute folder). Neither is
    a refusal that names the one command that sets it — a target project has no
    `core/` of its own, and "the scan is not here" would refuse every push of it.
    """
    root = os.path.abspath(str(repo))
    if os.path.isfile(os.path.join(root, "core", "hooks_check.py")):
        return root, None, ""
    answer, _why = _git_text(["config", "--get", HARNESS_KEY], root)
    if answer:
        home = answer
        if os.path.isabs(home) and os.path.isfile(
                os.path.join(home, "core", "hooks_check.py")):
            return os.path.abspath(home), None, ""
        return None, HARNESS_MISSING, (
            "git config %s names %s, which holds no core/hooks_check.py"
            % (HARNESS_KEY, home))
    return None, HARNESS_MISSING, (
        "this project has no core/hooks_check.py and names no installed harness; "
        "set one with: git config %s <folder holding core/hooks_check.py>"
        % (HARNESS_KEY,))


def _scan():
    """The project's own scan engine: the rules the gate itself applies.

    53: the import is made with bytecode off and the flag put back, so a
    project's own core/ gets no `__pycache__` — neither from the hook nor from a
    command a person runs there — and a caller that imports this module is not
    changed by it.
    """
    was = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        import scan_engine
    finally:
        sys.dont_write_bytecode = was
    return scan_engine


def derived_shapes(limit=2):
    """(rule, text) pairs the project's own scan refuses — at least two rules.

    A probe's bad commit is the project's bad shape, not a marker someone wrote
    for the checker: the shapes are the engine's own rules and each value is
    random. Fewer than two families means the engine and this probe disagree
    about what a bad commit is, which is a refusal of its own.
    """
    engine = _scan()
    chosen = []
    for rule, build in SHAPE_FAMILIES:
        text = build(synthetic_secret())
        if rule in engine.scan_text(text).rules:
            chosen.append((rule, text))
        if len(chosen) >= limit:
            break
    if len(chosen) < 2:
        raise HookRefused(
            "probe_gate_disagrees",
            "the project's scan refuses %d of %d bad shapes (one rule each); a "
            "probe needs two families, or one special case would satisfy it"
            % (len(chosen), len(SHAPE_FAMILIES)))
    return chosen


CLEAN_TEXT = "an ordinary line a scanner has nothing to say about\n"


def _shipped_hook_text():
    """The shipped hook's own text — one text, not a second copy (r44)."""
    here = os.path.dirname(os.path.abspath(__file__))
    target = os.path.join(os.path.dirname(here), ".githooks", "pre-push")
    try:
        with open(target, encoding="utf-8") as handle:
            return handle.read().replace("\r\n", "\n")
    except OSError:
        return ("#!/bin/sh\necho 'pre-push: no shipped hook beside this module'"
                " >&2\nexit 1\n")


#: The hook a fixture's tree carries, and the same text `HARNESS_HOOK_SHA256`
#: names: read from `.githooks/pre-push` at import, never kept beside it. A tree
#: without the file gets a stub that says so and refuses.
GATE_HOOK_SH = _shipped_hook_text()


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
    # 23: a relative hooks path is relative to the repository's TOP LEVEL, so a
    # check run from a subdirectory resolves the same folder as a push would.
    top, _why = _git_text(["rev-parse", "--show-toplevel"], os.path.abspath(repo))
    base = top or os.path.abspath(repo)
    return os.path.join(base, *value.replace("\\", "/").split("/"))


_REVIEWED_PATH = ".bvh/scan-reviewed.json"


def hook_digest(path):
    """sha256 of a hook file's bytes with line endings made LF, or None."""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


# The harness's own shipped hook, known by its digest (r40). A constant in this
# module, never a file beside it: a project that carries its own copy of the
# module would otherwise compare its hook with itself. A test keeps this equal
# to `.githooks/pre-push`.
HARNESS_HOOK_SHA256 = (
    "38674985a78049f38b0f97c68e0dcfeede4838da7c07e307d1b5e195e4bc4379")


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


def _probe_env(area, config, harness=None):
    """A hook sees this throwaway folder and no other repository or config.

    22d: the PATH is the caller's own — a hook whose `python` is missing on it
    is refused, exactly as a real push would refuse it. 21c: the harness value a
    real push would read is carried in, so a project that names its harness in
    the global config is probed as it runs.
    """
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
    if harness:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = HARNESS_KEY
        env["GIT_CONFIG_VALUE_0"] = harness
    for key in ("LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME"):
        os.makedirs(env[key], exist_ok=True)
    return env


def probe(repo, hook=PROBE_HOOK, seeded=None, clean=None, timeout=None):
    """Make a real `git push` with the project's hook in force: refused, then landed.

    The old probe ran the hook over a file in an empty repository, where the
    project's own gate is not there — so an honest hook refused the clean file
    (`hook_refused_clean`) and a permissive one (`exit 0`) passed, which is the
    inert hook the clause is about. This one works on a **throwaway tree of the
    project's own HEAD** (`git worktree add --detach`, in this process's temp;
    the shared `.git/config` is read, never written — a repository with no HEAD
    yet gets a fresh tree instead) and pushes to a **throwaway bare folder** with
    `core.hooksPath` naming the project's own hooks folder, so the hook sees the
    repository it guards:

      * a commit carrying a **synthetic secret assembled at run time** (an
        assignment and a bearer; no literal in the tree) must be **refused** —
        the push fails and the ref does not land — else `hook_did_not_refuse`;
      * the clean twin (a second throwaway tree, an ordinary line) must
        **land** — else `hook_refused_clean`. The clean leg landing is what tells
        a hook's refusal from any other push failure: the transport and the
        remote are the same in both legs, so a failed seeded leg beside a landed
        clean one is the hook's.

    `seeded`/`clean` are kept for a caller with its own two texts (a test); the
    files' *content* is what the probe commits. The timeout is injectable and a
    hook that hangs is killed with its whole process tree (`probe_timeout`). The
    hook other than pre-push has no real-push form (`probe_hook_unsupported`).
    """
    limit = PROBE_TIMEOUT if timeout is None else timeout
    if (seeded is None) != (clean is None):
        raise HookRefused("probe_flag_missing",
                          "a probe takes both texts or neither: --probe-seeded "
                          "and --probe-clean")
    report = check(repo, hook=hook)
    if not report.ok or report.code in NO_REPOSITORY:
        return report
    if hook != PROBE_HOOK:
        return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                      report.hooks_dir, report.hook_file,
                      code="probe_hook_unsupported",
                      detail="the real-push probe runs %r only" % (PROBE_HOOK,))
    _home, harness_code, harness_detail = engine_home(str(repo))
    needs_engine = False
    if report.hook_file:
        try:
            with open(report.hook_file, encoding="utf-8", errors="replace") as fh:
                needs_engine = HARNESS_KEY in fh.read()
        except OSError:
            needs_engine = False
    if needs_engine and harness_code is not None:
        # this hook looks its engine up (the shipped one does); without an engine
        # there is no hook to show, and the refusal names the one command
        return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                      report.hooks_dir, report.hook_file, code=harness_code,
                      detail=harness_detail)
    if seeded is not None:
        try:
            seeded_body = Path(seeded).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="probe_missing_file", detail=str(exc))
    else:
        seeded_body = None
    if clean is not None:
        try:
            clean_body = Path(clean).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                          report.hooks_dir, report.hook_file,
                          code="probe_missing_file", detail=str(exc))
    else:
        clean_body = CLEAN_TEXT
    # The project's own gate, run outside the hook, on the same bytes: the
    # hook's verdict must be the gate's. A text the gate allows cannot be the
    # probe's bad input, and a text the gate refuses cannot be its clean one —
    # so a hook written for the checker (a marker, a file name) has nothing here
    # to special-case.
    engine = _scan()
    if seeded_body is not None:
        bad = [("the caller's text", seeded_body)]
    else:
        try:
            bad = derived_shapes()
        except HookRefused as exc:
            return Report(report.repo, hook, report.hooks_path,
                          report.hooks_origin, report.hooks_dir,
                          report.hook_file, code=exc.code, detail=exc.detail)
    for rule, text in bad:
        verdict = engine.scan_text(text)
        if verdict.clean or not verdict.rules:
            return Report(report.repo, hook, report.hooks_path,
                          report.hooks_origin, report.hooks_dir,
                          report.hook_file, code="probe_gate_disagrees",
                          detail="the project's gate allows a text the probe "
                                 "calls bad (%s): the two disagree about what a "
                                 "bad commit is" % (rule,))
    clean_verdict = engine.scan_text(clean_body)
    if not clean_verdict.clean or clean_verdict.failed:
        return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                      report.hooks_dir, report.hook_file,
                      code="probe_gate_disagrees",
                      detail="the project's gate refuses the clean text (%s), so "
                             "no hook could accept it"
                             % (", ".join(clean_verdict.rules)
                                or "it could not be read"))
    area = tempfile.mkdtemp(prefix="bvh-hook-probe-")
    bare = os.path.join(area, "remote.git")
    config = os.path.join(area, "gitconfig")
    with open(config, "w", encoding="utf-8") as handle:
        handle.write("")
    _home, _code, _detail = engine_home(str(repo))
    harness_value = None
    # 55 (3b): the value the hook needs is the PROJECT's own, else the harness's
    # — reading it only from the harness made a project that names one answer
    # `harness_unset` in every leg
    harness_value, _why = _git_text(["config", "--get", HARNESS_KEY], str(repo))
    if not harness_value and _home:
        harness_value, _why = _git_text(["config", "--get", HARNESS_KEY], _home)
    env = _probe_env(area, config, harness=harness_value)

    def answer(code, detail=""):
        return Report(report.repo, hook, report.hooks_path, report.hooks_origin,
                      report.hooks_dir, report.hook_file, code=code,
                      detail=detail)

    def push(target, tree):
        return _git_tree(
            ["-c", "core.hooksPath=%s" % report.hooks_dir, "push", bare,
             "HEAD:refs/heads/%s" % target], cwd=tree, timeout=limit, env=env)

    def landed(name):
        code, _out, _err, _problem = _git_tree(
            ["--git-dir", bare, "rev-parse", "--verify",
             "refs/heads/%s" % name], cwd=area, timeout=60, env=env)
        return code == 0

    def refused_by_the_hook(answer_text, rule):
        """41: a refusal is the hook's own answer naming scan_refused and the
        rule; a crash, a missing file or exit 2 is a broken hook, not a pass.
        A caller's own text has no rule name (`the caller's text`)."""
        if "scan_refused" not in answer_text:
            return False
        return rule == "the caller's text" or rule in answer_text

    def broken(rule, out, err):
        return answer(
            "probe_hook_broken",
            "the hook refused the %s text without naming scan_refused: %s"
            % (rule, ((out or "") + (err or "")).strip()[-300:] or "no output"))

    worktrees = []
    state = {"work": None, "base": None}

    def sync_engine(tree):
        """22a: the leg runs the engine a real push would run: the working tree's."""
        for name in ("core", ".githooks"):
            source = os.path.join(repo, name)
            if os.path.isdir(source):
                shutil.copytree(source, os.path.join(tree, name),
                                dirs_exist_ok=True)

    def prepare(name):
        """The one throwaway tree, reset to the project's HEAD.

        A checkout of the project's HEAD (a worktree), or a fresh repository when
        it has no commit. Each leg resets the same tree: one worktree per probe
        instead of one per leg.
        """
        if state["work"] is None:
            tree = os.path.join(area, "work")
            done = _git(["worktree", "add", "--detach", tree, "HEAD"],
                        cwd=repo, env=env)
            if done.returncode == 0:
                worktrees.append(tree)
                state["work"] = tree
                state["base"] = _git(["rev-parse", "HEAD"], cwd=tree,
                                      env=env).stdout.strip() or None
            else:
                os.makedirs(tree, exist_ok=True)
                done = _git(["init", "--quiet", tree], cwd=area, env=env)
                if done.returncode != 0:
                    return None, (done.stdout + done.stderr).strip()[-300:]
                state["work"] = tree
                state["base"] = None
        tree = state["work"]
        if state["base"] is not None:
            # reset is enough: every leg's files are committed before its push
            _git(["reset", "--hard", "--quiet", state["base"]], cwd=tree,
                 env=env)
            return tree, None
        # no commit to reset to: each leg gets a fresh repository, or one leg's
        # bad commit would ride into the next leg's push
        shutil.rmtree(tree, ignore_errors=True)
        os.makedirs(tree, exist_ok=True)
        done = _git(["init", "--quiet", tree], cwd=area, env=env)
        if done.returncode != 0:
            return None, (done.stdout + done.stderr).strip()[-300:]
        # 55 (3b): a worktree inherits the project's config; a fresh repository
        # does not, and the hook there read `harness_unset` for a working hook.
        if harness_value:
            _git(["config", HARNESS_KEY, harness_value], cwd=tree, env=env)
        return tree, None

    try:
        done = _git(["init", "--bare", "--quiet", bare], cwd=area, env=env)
        if done.returncode != 0:
            return answer("probe_area_failed",
                          (done.stdout + done.stderr).strip()[-300:])
        ident = ["-c", "user.name=bvh-probe", "-c",
                 "user.email=bvh-probe@example.invalid"]
        # The bare folder is given the project's own history first, with the
        # hooks off: this `--no-verify` is the probe's own and stays inside its
        # throwaway repository (nothing of the project's is touched). The hook
        # asks the remote what it holds, and a remote that answered "nothing"
        # would make every leg read the project's whole history. A repository
        # with no
        # commit has none to give.
        head_here = _git(["rev-parse", "--verify", "-q", "HEAD"], cwd=repo,
                         env=env)
        if head_here.returncode == 0:
            seed_work, failure = prepare("seed")
            if failure is not None:
                return answer("probe_area_failed", failure)
            seeded = _git_tree(["-c", "core.hooksPath=/nonexistent", "push",
                                "--no-verify", bare, "HEAD:refs/heads/seed"],
                               cwd=seed_work, timeout=limit, env=env)
            if seeded[0] != 0:
                return answer("probe_area_failed",
                              "the bare folder cannot be given the project's "
                              "history (%s)"
                              % ((seeded[1] + seeded[2]).strip()[-300:],))
        # three real pushes, each one meaning: (1) a bad commit under a CLEAN tip
        # (a hook reading only the tip passes it, and a hook that knows only the
        # second family passes it too), (2) the second family alone, (3) clean
        rule, text = bad[0]
        first_work, failure = prepare("bad-1")
        if failure is not None:
            return answer("probe_area_failed", failure)
        name = "probe-%s.txt" % synthetic_secret()
        with open(os.path.join(first_work, name), "w", encoding="utf-8",
                  newline="") as handle:
            handle.write(text)
        _git(ident + ["add", name], cwd=first_work, env=env)
        _git(ident + ["commit", "-qm", "sync: %s" % (synthetic_secret()[:8],)],
             cwd=first_work, env=env)
        clean_name = "probe-%s.txt" % synthetic_secret()
        with open(os.path.join(first_work, clean_name), "w", encoding="utf-8",
                  newline="") as handle:
            handle.write(clean_body)
        _git(ident + ["add", clean_name], cwd=first_work, env=env)
        _git(ident + ["commit", "-qm", "sync: %s" % (synthetic_secret()[:8],)],
             cwd=first_work, env=env)
        sync_engine(first_work)
        code, out, err, problem = push("bad-1", first_work)
        if problem == "timeout":
            return answer("probe_timeout",
                          "the hook ran longer than %ss on the first bad push "
                          "and was killed with its tree" % limit)
        if code == 0 or landed("bad-1"):
            return answer("hook_did_not_refuse",
                          "a bad commit buried under a clean tip was accepted "
                          "(%s): the hook read the tip only" % (rule,))
        if not refused_by_the_hook((out or "") + (err or ""), rule):
            return broken(rule, out, err)
        # the second family, alone: a hook that special-cases one shape is caught
        second_rule, second_text = bad[1] if len(bad) > 1 else bad[0]
        second_work, failure = prepare("bad-2")
        if failure is not None:
            return answer("probe_area_failed", failure)
        name = "probe-%s.txt" % synthetic_secret()
        with open(os.path.join(second_work, name), "w", encoding="utf-8",
                  newline="") as handle:
            handle.write(second_text)
        _git(ident + ["add", name], cwd=second_work, env=env)
        _git(ident + ["commit", "-qm", "sync: %s" % (synthetic_secret()[:8],)],
             cwd=second_work, env=env)
        sync_engine(second_work)
        code, out, err, problem = push("bad-2", second_work)
        if problem == "timeout":
            return answer("probe_timeout",
                          "the hook ran longer than %ss on the second bad push "
                          "and was killed with its tree" % limit)
        if code == 0 or landed("bad-2"):
            return answer("hook_did_not_refuse",
                          "the %s commit was accepted by the hook; the "
                          "project's gate refuses that text" % (second_rule,))
        if not refused_by_the_hook((out or "") + (err or ""), second_rule):
            return broken(second_rule, out, err)
        # a bad commit with a clean one on top: a hook that reads only the tip's
        # own diff sees the clean file and nothing else, so it passes this push
        rule, text = bad[0]
        history_work, failure = prepare("history")
        if failure is not None:
            return answer("probe_area_failed", failure)
        bad_name = "probe-%s.txt" % synthetic_secret()
        with open(os.path.join(history_work, bad_name), "w", encoding="utf-8",
                  newline="") as handle:
            handle.write(text)
        _git(ident + ["add", bad_name], cwd=history_work, env=env)
        _git(ident + ["commit", "-qm", "sync: %s" % (synthetic_secret()[:8],)],
             cwd=history_work, env=env)
        clean_name = "probe-%s.txt" % synthetic_secret()
        with open(os.path.join(history_work, clean_name), "w", encoding="utf-8",
                  newline="") as handle:
            handle.write(clean_body)
        _git(ident + ["add", clean_name], cwd=history_work, env=env)
        _git(ident + ["commit", "-qm", "sync: %s" % (synthetic_secret()[:8],)],
             cwd=history_work, env=env)
        # 46: the leg runs the engine a real push runs, like the other two: a
        # hook that resolves its verb needs it here as well, or it cannot answer
        sync_engine(history_work)
        code, out, err, problem = push("history", history_work)
        if problem == "timeout":
            return answer("probe_timeout",
                          "the hook ran longer than %ss on the history push and "
                          "was killed with its tree" % limit)
        if code == 0 or landed("history"):
            return answer("hook_did_not_refuse",
                          "a bad commit buried under a clean tip was accepted: "
                          "the hook read the tip only")
        if not refused_by_the_hook((out or "") + (err or ""), rule):
            return broken(rule, out, err)
        # the clean twin is another throwaway tree: no faithful commit is in its
        # history, so a hook that reads the pushed commit's diff sees only the
        # clean file (a hook that refuses it is `hook_refused_clean`, not a side
        # effect of the bad ones)
        clean_work, failure = prepare("clean")
        if failure is not None:
            return answer("probe_area_failed", failure)
        clean_path = os.path.join(clean_work, "probe-%s.txt" % synthetic_secret())
        with open(clean_path, "w", encoding="utf-8", newline="") as handle:
            handle.write(clean_body)
        _git(ident + ["add", "-A"], cwd=clean_work, env=env)
        _git(ident + ["commit", "-qm", "sync: %s" % (synthetic_secret()[:8],)], cwd=clean_work,
             env=env)
        sync_engine(clean_work)
        code, out, err, problem = push("clean", clean_work)
        if problem == "timeout":
            return answer("probe_timeout",
                          "the hook ran longer than %ss on the clean push and "
                          "was killed with its tree" % limit)
        if code != 0 or not landed("clean"):
            return answer("hook_refused_clean",
                          (out + err).strip()[-300:]
                          or "the clean commit did not land")
        return report
    finally:
        for tree in worktrees:
            try:
                _git(["worktree", "remove", "--force", tree], cwd=repo, env=env)
            except Exception:                  # noqa: BLE001 - the area goes anyway
                pass
        # No `git worktree prune` here: prune drops the entries of other
        # people's worktrees whose folder happens to be away. Only what this
        # probe added is removed, by name.
        shutil.rmtree(area, ignore_errors=True)


def fingerprint(repo, hook=PROBE_HOOK):
    """A hash of what the hook is: its folder's files, `.bvh/prepush.json`, the
    scripts its jobs run; None when the hooks folder cannot be read."""
    import hashlib
    digest = hashlib.sha256()

    def feed(label, body):
        digest.update(label.encode("utf-8") + b"\0")
        if isinstance(body, str):
            body = body.encode("utf-8")
        # git may check the same file out with other line endings in a worktree
        # (core.autocrlf); a hook that differs only there is the same hook
        digest.update(body.replace(b"\r\n", b"\n"))
        digest.update(b"\0")

    report = check(repo, hook=hook)
    if report.hooks_dir is None or not os.path.isdir(report.hooks_dir):
        return None
    for base, dirs, names in os.walk(report.hooks_dir):
        dirs.sort()
        for name in sorted(names):
            path = os.path.join(base, name)
            try:
                with open(path, "rb") as handle:
                    body = handle.read()
            except OSError:
                return None
            feed(os.path.relpath(path, report.hooks_dir).replace(os.sep, "/"), body)
    root = os.path.abspath(str(repo))
    # The hook's own engine is part of what it is: change the scan rules or the
    # check itself and a record made before that no longer names this gate. The
    # engine is the one the hook would run — the project's own core/, else the
    # harness the project names — and this module's folder when it names none.
    home, _code, _detail = engine_home(root)
    here = home or os.path.dirname(os.path.abspath(__file__))
    # 22b: which harness the hook resolves is part of what it is — unsetting or
    # changing `bvh.harness` changes the fingerprint.
    harness_value, _why = _git_text(["config", "--get", HARNESS_KEY], root)
    feed("engine/harness", (harness_value or "").encode("utf-8"))
    for name in ("hooks_check.py", "scan_engine.py", "scan_rules.json"):
        path = os.path.join(here, "core", name) if home else os.path.join(
            here, name)
        body = None
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                body = handle.read()
        feed("engine/%s" % (name,), body if body is not None else b"")
    try:
        with open(os.path.join(root, ".bvh", "prepush.json"), "rb") as handle:
            prepush = handle.read()
    except OSError:
        prepush = b""
    feed(".bvh/prepush.json", prepush)
    try:
        config = json.loads(prepush.decode("utf-8")) if prepush else {}
    except ValueError:
        config = {}
    for job in (config.get("jobs") or () if isinstance(config, dict) else ()):
        command = job.get("command") if isinstance(job, dict) else None
        if not isinstance(command, list):
            continue
        for part in command[1:]:
            if not isinstance(part, str) or not part.endswith(".py"):
                continue
            path = os.path.join(root, part)
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as handle:
                feed(part, handle.read())
    return digest.hexdigest()


SCAN_REFUSED = "scan_refused"
SCAN_UNREADABLE = "scan_unreadable"


def scan_tree_command(root):
    """The project's own scan of a tree, as the shipped hook asks it.

    A finding is `scan_refused`; a file found and not read is `scan_unreadable`
    (a scan that read less than it found is never "clean"). The answer names
    rules and counts only, never the matched text.
    """
    engine = _scan()
    result = engine.scan_tree(root)
    if result.findings:
        code = SCAN_REFUSED
    elif result.failed or result.read != result.found:
        code = SCAN_UNREADABLE
    else:
        code = None
    return {"schema": "bvh.hooks-scan/1", "ok": code is None, "code": code,
            "root": os.path.abspath(str(root)), "rules": result.rules,
            "hits": result.hits, "found": result.found, "read": result.read,
            "failed": result.failed}


def scan_paths_command(paths):
    """The project's own scan of named files.

    A path that is not there is `scan_missing` — never a silent clean: a hook
    that names a file it could not read has learned nothing. A file found and
    not read is `scan_unreadable`.
    """
    engine = _scan()
    found = read = failed = 0
    rules = set()
    missing = []
    for path in paths:
        if not os.path.isfile(path):
            missing.append(path)
            continue
        result = engine.scan_file(path)
        found += result.found
        read += result.read
        failed += result.failed
        rules.update(result.rules)
    if rules:
        code = SCAN_REFUSED
    elif missing:
        code = SCAN_MISSING
    elif failed or read != found:
        code = SCAN_UNREADABLE
    else:
        code = None
    return {"schema": "bvh.hooks-scan/1", "ok": code is None, "code": code,
            "paths": len(list(paths)), "missing": len(missing),
            "rules": sorted(rules), "found": found, "read": read,
            "failed": failed}


SCAN_MISSING = "scan_missing"
PUSH_LINE_UNREADABLE = "push_line_unreadable"
_ZERO = ("0" * 40, "0" * 64)


def _git_answer(argv, cwd, feed=None, env=None):
    """(code, bytes, text-error): git's own answer, with its failure named.

    Every `GIT_*` variable is dropped unless the caller names its own
    environment: git reads the tree it is pointed at by `cwd`, never a caller's
    `GIT_DIR`.
    """
    try:
        run = subprocess.run(["git", *argv], cwd=cwd, capture_output=True,
                             timeout=300,
                             input=feed.encode("utf-8") if feed else None,
                             env=env or _clean_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, b"", "%s: %s" % (type(exc).__name__, exc)
    return run.returncode, run.stdout, (run.stderr or b"").decode(
        "utf-8", "replace").strip()


def _git_text(argv, cwd, feed=None, env=None):
    code, out, err = _git_answer(argv, cwd, feed=feed, env=env)
    if code != 0:
        return None, err
    return out.decode("utf-8", "replace").strip(), None


#: The variables that point git at a *repository*: dropped before every call the
#: module makes. Everything else is kept — a push that logs in through
#: `GIT_SSH_COMMAND`, `GIT_ASKPASS` or `-c` (`GIT_CONFIG_PARAMETERS`) must be able
#: to ask its remote, or the question itself would be refused.
_REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
             "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX",
             "GIT_QUARANTINE_PATH")


def _repo_env():
    """The caller's environment without the variables that name a repository."""
    env = dict(os.environ)
    for name in _REPO_ENV:
        env.pop(name, None)
    return env


REMOTE_SILENT = "remote_unreadable"
_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]*@")


def _no_userinfo(text):
    """A URL's user and token out of a text: `scheme://user:token@host` -> host."""
    return _USERINFO.sub(r"\1", text or "")


def remote_shas(repo, url):
    """(shas, default_sha, code, detail): what the remote answers, one question.

    The local `refs/remotes/<name>/` is only our memory of the remote: after a
    remote reset it names commits the remote no longer has, and the push would
    carry a secret the memory called "already there". The remote is asked
    instead; a remote that cannot be asked is a refusal — the push itself would
    need the same remote. `--symref` names the **default branch** in the same
    answer (r40): the reviewed list is read from the commit that branch holds
    now, one source for every push. The call keeps the caller's login variables
    (only the repository-pointing ones are dropped) and its error text loses any
    userinfo a URL may carry.
    """
    if not url:
        return None, None, REMOTE_SILENT, "the push names no remote URL to ask"
    try:
        run = subprocess.run(["git", "ls-remote", "--symref", "--", url],
                             cwd=repo, capture_output=True, text=True,
                             timeout=120, env=_repo_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, None, REMOTE_SILENT, "the remote cannot be asked (%s)" % (
            type(exc).__name__,)
    if run.returncode != 0:
        return None, None, REMOTE_SILENT, (
            "the remote did not answer: %s"
            % (_no_userinfo(run.stderr or "").strip()[-200:],))
    shas = set()
    named = {}
    head_ref = None
    head_sha = None
    for line in run.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "ref:" and parts[2] == "HEAD":
            head_ref = parts[1]
        elif len(parts) == 2:
            shas.add(parts[0])
            named[parts[1]] = parts[0]
            if parts[1] == "HEAD":
                head_sha = parts[0]
    default = named.get(head_ref) if head_ref else head_sha
    return shas, default, None, ""


def _batch_check(repo, shas):
    """{sha: type} for many shas in ONE `git cat-file --batch-check`."""
    if not shas:
        return {}
    try:
        process = subprocess.Popen(["git", "cat-file", "--batch-check"], cwd=repo,
                                   stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=_clean_env())
    except OSError:
        return {}
    out, _err = process.communicate(
        (chr(10).join(shas) + chr(10)).encode("utf-8"), timeout=600)
    kinds = {}
    for line in out.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            kinds[parts[0]] = parts[1]
    return kinds


def _cat_file_batch(repo, shas):
    """({sha: (type, bytes)}, problems) from ONE .

    Read by index, never by slicing the rest of the stream: the whole history is
    tens of megabytes, and a copy per object would be quadratic.
    """
    if not shas:
        return {}, []
    try:
        process = subprocess.Popen(["git", "cat-file", "--batch"], cwd=repo,
                                   stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
    except OSError as exc:
        return {}, ["git cat-file cannot start (%s)" % (type(exc).__name__,)]
    payload = (chr(10).join(shas) + chr(10)).encode("utf-8")
    out, err = process.communicate(payload, timeout=600)
    bodies, problems, at = {}, [], 0
    while True:
        end = out.find(bytes([10]), at)
        if end < 0:
            break
        header = out[at:end].decode("utf-8", "replace").split()
        at = end + 1
        if len(header) < 3 or header[-1] in ("missing", "ambiguous"):
            problems.append("an object cannot be read (%s)"
                            % (" ".join(header[:2]) or "no header",))
            continue
        size = int(header[2])
        bodies[header[0]] = (header[1], out[at:at + size])
        at += size + 1
    text = (err or b"").decode("utf-8", "replace").strip()
    if process.returncode != 0 and text:
        problems.append("git cat-file ended %s: %s"
                        % (process.returncode, text[-200:]))
    return bodies, problems


def prepush_command(repo, stream, remote=None, url=None):
    """The pre-push gate: what the remote lacks, in one object walk, scanned.

    git feeds the refs on stdin and gives the hook the remote's name and URL.
    The remote is **asked** (`git ls-remote`, with the caller's login variables
    kept) for the shas it holds; `git cat-file --batch-check` says in one call
    which of those and of the pushed shas exist here; `git rev-list --objects
    --stdin` names every new object — commits, trees, renames, tags and merges
    included — with the shas on its **standard input**, never on the command
    line (a remote with 750 refs is past Windows' 32767 characters). One `git
    cat-file --batch` reads the objects; a blob's text and a commit's or a
    tag's **message** are scanned (a tree has no text; a submodule is never
    listed). The reviewed list a push may rely on has ONE source (r40): the
    commit the remote's **default branch** holds now — never the ref's own
    remote sha, a side branch, a tag, or one its own commits carry. A remote
    that does not answer refuses (`remote_unreadable`): the push itself would
    need it. The answer never carries the URL — a URL can hold a token.
    Anything that cannot be read refuses by name.
    """
    engine = _scan()
    have, default_sha, code, detail = remote_shas(repo, url)
    if code is not None:
        return {"schema": "bvh.hooks-scan/1", "ok": False, "code": code,
                "detail": detail, "remote": _no_userinfo(remote) or None}
    pushed = []
    refs = []
    for line in stream:
        line = line.strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) != 4:
            return {"schema": "bvh.hooks-scan/1", "ok": False,
                    "code": PUSH_LINE_UNREADABLE,
                    "detail": "a pre-push line is not four fields: %r"
                              % (line[:120],)}
        _local_ref, local_sha, _remote_ref, remote_sha = fields
        if local_sha not in _ZERO:
            pushed.append(local_sha)
            refs.append((local_sha,
                         None if remote_sha in _ZERO else remote_sha))
    kinds = _batch_check(repo, pushed + sorted(have))
    problems = ["the pushed object %s is not here" % (sha,)
                for sha in pushed if kinds.get(sha) in (None, "missing")]
    known = [sha for sha in sorted(have)
             if kinds.get(sha) not in (None, "missing")]
    if not pushed:
        return {"schema": "bvh.hooks-scan/1", "ok": True, "code": None,
                "remote": _no_userinfo(remote) or None, "objects": 0, "blobs": 0,
                "commits": 0, "gitlinks": 0, "rules": [], "hits": 0,
                "problems": problems}
    # 21a/40: the reviewed list a push may rely on is ONE source for every push
    # — the commit the remote's DEFAULT branch holds now (asked in the same
    # `ls-remote --symref`), never the ref's own remote sha (a list put on a
    # side branch would then allow a later push that never reached the default
    # branch), never a tag, never "one of" the commits. Unknown, empty, or not
    # here: no list, and a hit is refused.
    reviewed = []
    source = None
    if default_sha and kinds.get(default_sha) == "commit":
        source = default_sha
    if source:
        document, _why = _git_text(["show", "%s:%s" % (source, _REVIEWED_PATH)],
                                   repo)
        if document:
            try:
                reviewed = _scan().reviewed_entries(json.loads(document))
            except ValueError:
                reviewed = []
    feed = chr(10).join(pushed + ["^" + sha for sha in known]) + chr(10)
    listing, why = _git_text(["rev-list", "--objects", "--stdin"], repo,
                             feed=feed)
    if listing is None:
        problems.append("the new objects cannot be listed (%s)"
                        % (_no_userinfo(why or ""),))
        listing = ""
    shas, paths = [], {}
    for line in listing.splitlines():
        if not line:
            continue
        parts = line.split(" ", 1)
        shas.append(parts[0])
        if len(parts) > 1:
            paths[parts[0]] = parts[1]
    commits = sum(1 for line in listing.splitlines()
                  if line and " " not in line)
    # 4d: a push brings PATHS as well as objects — a blob NEW to the remote can
    # be placed at two paths by the same push, and the object walk names it
    # once. Each changed path is judged under its own spelling; a blob the
    # remote already holds publishes nothing new and is left alone.
    pairs = [(sha, paths.get(sha)) for sha in shas]
    extra = []
    if known and pushed:
        named = {sha: path for sha, path in pairs}
        seen = set(pairs)
        wanted = []
        # Each pushed ref against its OWN base (its remote sha; a new ref falls
        # back to the default branch's commit), so a second ref's new paths are
        # not judged against the first ref's base. This base is the walk's only;
        # the reviewed list has the one source above (r40).
        for local_sha, remote_sha in refs:
            base_sha = (remote_sha if remote_sha
                        and kinds.get(remote_sha) not in (None, "missing")
                        else source)
            if not base_sha:
                continue
            listing2, _why = _git_text(
                ["diff", "--name-only", "-z", "--no-renames",
                 base_sha, local_sha], repo)
            for path in (listing2 or "").split(chr(0)):
                if not path:
                    continue
                blob, _why = _git_text(
                    ["rev-parse", "%s:%s" % (local_sha, path)], repo)
                if not blob or named.get(blob) == path:
                    continue
                if (blob, path) in seen:
                    continue
                seen.add((blob, path))
                wanted.append((blob, path))
        # A blob the remote already holds is NOT judged again at a second path:
        # the push publishes nothing new, and a merge of a branch the remote has
        # carries the branch's files into the tip without bringing them to the
        # remote (4d, corrected in r39). One walk of what the remote holds
        # decides that, and only when a changed path's blob is outside the walk.
        theirs = set()
        if wanted:
            walk, _why = _git_text(
                ["rev-list", "--objects", "--stdin"], repo,
                feed=chr(10).join(known) + chr(10))
            theirs = {line.split(" ", 1)[0]
                      for line in (walk or "").splitlines() if line}
        for blob, path in wanted:
            if blob in theirs:
                continue
            pairs.append((blob, path))
            if blob not in shas:
                extra.append(blob)
    bodies, unreadable = _cat_file_batch(repo, shas + extra)
    problems.extend(unreadable)
    rules, hits, blobs = set(), 0, 0
    for sha, here in pairs:
        if sha not in bodies:
            problems.append("object %s cannot be read" % (sha,))
            continue
        kind, body = bodies[sha]
        if kind not in ("blob", "commit", "tag"):
            continue
        if kind == "blob":
            blobs += 1
        # a commit's or a tag's headers (author, committer, tagger) and its
        # message are text a push publishes: the whole body is read
        result = engine.scan_text(body, reviewed=reviewed,
                                  path=here or "%s:%s" % (kind, sha))
        rules.update(result.rules)
        hits += result.hits
    if rules:
        code = SCAN_REFUSED
        # 59: every refusal by hits names the way out, not only an empty remote's
        problems.append(
            "the way out: a hit you have read and accepted goes into %s by "
            "path, rule and digest — reviewed, and present on the remote's "
            "default branch, which is where the list is read from. Never by "
            "loosening a rule or a marker." % (_REVIEWED_PATH,))
        if source is None:
            problems.append(
                "no reviewed list was read: no commit on the remote's default "
                "branch holds %s yet. A list counts as reviewed only from that "
                "branch, so the branch needs protection (pull requests only). "
                "Review the hit and take it out, or have the entry reviewed into "
                "the default branch first; an empty remote gets its first "
                "commit without the hit." % (_REVIEWED_PATH,))
            if default_sha and kinds.get(default_sha) in (None, "missing"):
                where = ("" if not remote or "://" in str(remote)
                         else " " + str(remote))
                problems.append(
                    "the default branch's commit %s is not here: run `git "
                    "fetch%s` first" % (default_sha[:12], where))
    elif problems:
        code = SCAN_UNREADABLE
    else:
        code = None
    return {"schema": "bvh.hooks-scan/1", "ok": code is None, "code": code,
            "remote": _no_userinfo(remote) or None,
            "asked": len(have), "excluded": len(known),
            "objects": len(shas), "blobs": blobs, "commits": commits,
            "gitlinks": 0, "rules": sorted(rules), "hits": hits,
            "problems": problems}


def repo_identity(repo):
    """A stable name for the project a checkout belongs to, or None.

    The **common** git dir, so a lane's worktree and its project answer one
    name: one record per project, never one folder of records shared by two.
    """
    import hashlib
    answer, _why = _git_text(["rev-parse", "--git-common-dir"],
                             os.path.abspath(str(repo)))
    if not answer:
        return None
    common = answer if os.path.isabs(answer) else os.path.join(
        os.path.abspath(str(repo)), answer)
    path = os.path.normcase(os.path.realpath(common))
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def record_path(path=None, repo=None):
    """The machine-local record for one project, a launch writes it and a
    pre-push path reads it."""
    if path is not None:
        return os.path.abspath(str(path))
    state = os.environ.get("BVH_PATH_STATE")
    if not state:
        import paths
        state = paths.get("state")
    identity = repo_identity(repo) if repo is not None else None
    name = "hooks-probe.json" if identity is None else (
        "hooks-probe-%s.json" % (identity[:16],))
    return os.path.join(state, name)


def record(repo, hook=PROBE_HOOK, path=None, timeout=None):
    """Probe once, and record the answer bound to the fingerprint it was made on."""
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    identity = repo_identity(repo)
    mine = fingerprint(repo, hook=hook)
    if mine is None:
        raise HookRefused("hooks_path_unset",
                          "the hooks folder cannot be read, so no record can "
                          "name it")
    report = probe(repo, hook=hook, timeout=timeout)
    body = {"schema": RECORD_SCHEMA, "repo": os.path.abspath(str(repo)),
            "identity": identity, "hook": hook, "fingerprint": mine,
            "code": report.code, "detail": report.detail, "at": stamp}
    target = record_path(path, repo=repo)
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    import secrets
    import time
    temporary = target + ".tmp-" + str(os.getpid()) + "-" + secrets.token_hex(4)
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(body, handle, indent=2, sort_keys=True)
    for _attempt in range(30):
        try:
            os.replace(temporary, target)
            return body
        except PermissionError:
            # another launch is reading the record; on Windows the replace needs
            # it closed, so wait a moment and try again
            time.sleep(0.1)
    try:
        os.unlink(temporary)
    except OSError:
        pass
    stands, _code, _why = record_problem(repo, hook=hook, path=path)
    if stands is not None:
        # the other launch's record means the same thing; take it
        return stands
    raise HookRefused("record_unwritable",
                      "the record at %s cannot be replaced" % (target,))


RECORD_MISSING = "probe_record_missing"
RECORD_STALE = "probe_record_stale"


def report_hook_file(repo, hook):
    """The hook file the record names, or the empty path when there is none."""
    report = check(repo, hook=hook)
    return report.hook_file or ""


def hook_is_shipped(repo, hook=PROBE_HOOK):
    """True when the hook in force is the harness's own, by digest (r41)."""
    return hook_digest(report_hook_file(repo, hook)) == HARNESS_HOOK_SHA256


def record_problem(repo, hook=PROBE_HOOK, path=None):
    """(body, code, detail): a passing record for this hook, or why none stands.

    `code` is None when the record stands, `probe_record_missing` when there is
    none to read, `probe_record_stale` when the hooks or the gate changed since
    it was made or the probe it holds did not pass — each named, never one word
    for three states.
    """
    mine = fingerprint(repo, hook=hook)
    if mine is None:
        return None, "hooks_path_unset", "the hooks folder cannot be read"
    target = record_path(path, repo=repo)
    try:
        with open(target, encoding="utf-8") as handle:
            body = json.load(handle)
    except OSError:
        return None, RECORD_MISSING, "no probe record at %s" % target
    except ValueError:
        return None, RECORD_STALE, ("the probe record at %s is not JSON"
                                    % target)
    if not isinstance(body, dict) or body.get("schema") != RECORD_SCHEMA:
        return None, RECORD_STALE, ("the probe record at %s is not a hooks probe"
                                    % target)
    if body.get("hook") != hook:
        return None, RECORD_STALE, ("the record at %s names the hook %r, not %r"
                                    % (target, body.get("hook"), hook))
    identity = repo_identity(repo)
    if identity is not None and body.get("identity") != identity:
        return None, RECORD_STALE, ("the record at %s names another project"
                                    % target)
    if body.get("fingerprint") != mine:
        return None, RECORD_STALE, ("the hooks or the gate changed since the "
                                    "record at %s was made" % target)
    if body.get("code") is not None:
        return None, RECORD_STALE, ("the recorded probe answered %s: %s"
                                    % (body.get("code"),
                                       body.get("detail") or "no detail"))
    return body, None, ""


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the hook configuration.")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--hook", default=PROBE_HOOK)
    parser.add_argument("--probe-seeded", default=None)
    parser.add_argument("--probe-clean", default=None)
    parser.add_argument("--probe", action="store_true",
                        help="a real push with the project's own bad shapes and "
                             "a clean twin")
    parser.add_argument("--record", action="store_true",
                        help="probe once and write the record a launch and a "
                             "pre-push path read")
    parser.add_argument("--certify", action="store_true",
                        help="answer whether a record names this hook as it "
                             "stands now (exit 0 yes, 1 no)")
    parser.add_argument("--record-path", default=None)
    parser.add_argument("--scan-tree", default=None,
                        help="the project's own scan of a tree: exit 0 clean, "
                             "1 with the code scan_refused or scan_unreadable")
    parser.add_argument("--scan-paths", nargs="+", default=None,
                        help="the project's own scan of named files")
    parser.add_argument("--pre-push", action="store_true",
                        help="the pre-push gate: read git's stdin lines and scan "
                             "every commit the push brings")
    parser.add_argument("--remote", default=None,
                        help="the remote's name as git gave the hook")
    parser.add_argument("--url", default=None,
                        help="the remote's URL as git gave the hook; the shas "
                             "it holds are asked for, never guessed")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        if args.pre_push:
            document = prepush_command(args.repo or os.getcwd(), sys.stdin,
                                       remote=args.remote, url=args.url)
            print(json.dumps(document, indent=2))
            return 0 if document["ok"] else 1
        if args.scan_tree:
            document = scan_tree_command(args.scan_tree)
            print(json.dumps(document, indent=2))
            return 0 if document["ok"] else 1
        if args.scan_paths:
            document = scan_paths_command(args.scan_paths)
            print(json.dumps(document, indent=2))
            return 0 if document["ok"] else 1
        if not args.repo:
            parser.error("--repo is required for this answer")
        if args.certify:
            # 43: the same rule as the launch and the bar's push — a record only
            # certifies the harness's own hook, never a delegating one
            if not hook_is_shipped(args.repo, hook=args.hook):
                print(json.dumps({"ok": False, "code": "hook_not_shipped",
                                  "detail": "the hook in force is not the "
                                            "harness's own (set core.hooksPath "
                                            "to its .githooks, or copy its "
                                            "pre-push)",
                                  "record": str(record_path(args.record_path))},
                                 indent=2))
                return 1
            body, code, detail = record_problem(args.repo, hook=args.hook,
                                                path=args.record_path)
            print(json.dumps({"ok": body is not None, "code": code,
                              "detail": detail,
                              "record": str(record_path(args.record_path))},
                             indent=2))
            return 0 if body is not None else 1
        if args.record:
            body = record(args.repo, hook=args.hook, path=args.record_path)
            print(json.dumps(body, indent=2, sort_keys=True))
            return 0 if body.get("code") is None else 1
        if args.probe or args.probe_seeded or args.probe_clean:
            report = probe(args.repo, args.hook, args.probe_seeded,
                           args.probe_clean)
        else:
            report = check(args.repo, hook=args.hook)
    except HookRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail},
                         indent=2))
        return 1
    print(json.dumps(report.as_dict(), indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    # 53: a command run inside a project writes nothing into it — the user's own
    # interpreter would leave __pycache__ beside the module it runs
    sys.dont_write_bytecode = True
    sys.exit(main())
