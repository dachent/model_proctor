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
import json
import os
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
    """The project's own scan engine: the rules the gate itself applies."""
    import scan_engine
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

#: A project's own pre-push hook in shell, the same rule as `--pre-push`: every
#: commit a push brings, read as content, refused on the project's own shapes.
#: The shipped `.githooks/pre-push` calls the verb instead; this text is for a
#: checkout that must carry a hook of its own, and for the tests that need one.
GATE_HOOK_SH = """#!/bin/sh
set -eu
remote="${1:-}"
case "$remote" in
  ""|*/*|*:*|*\\\\*) only=--remotes ;;
  *) only="--remotes=$remote" ;;
esac
status=0
while read local_ref local_sha remote_ref remote_sha; do
  case "$local_sha" in
    0000000000000000000000000000000000000000) continue ;;
  esac
  case "$remote_sha" in
    0000000000000000000000000000000000000000|"")
      set -- $(git rev-list "$local_sha" --not "$only") || exit 1 ;;
    *)
      set -- $(git rev-list "$local_sha" --not "$remote_sha" "$only") || exit 1 ;;
  esac
  for commit in "$@"; do
    if git diff-tree -r --root --no-commit-id -p --cc "$commit" 2>/dev/null \\
        | grep -Eq 'api_key[[:space:]]*[=:]|Bearer [A-Za-z0-9._~+/=-]{20,}|BEGIN [A-Z ]*PRIVATE KEY'; then
      status=1
    fi
  done
done
exit $status
"""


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
    env = _probe_env(area, config)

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

    worktrees = []

    def prepare(name):
        """One throwaway tree: a checkout of the project's HEAD, or a fresh repo.

        An empty repository has no HEAD to check out; the hook is what is under
        test, and it runs in a fresh tree all the same.
        """
        tree = os.path.join(area, name)
        head = _git(["rev-parse", "--verify", "-q", "HEAD"], cwd=repo, env=env)
        if head.returncode == 0:
            done = _git(["worktree", "add", "--detach", tree, "HEAD"],
                        cwd=repo, env=env)
            if done.returncode != 0:
                return None, (done.stdout + done.stderr).strip()[-300:]
            worktrees.append(tree)
            return tree, None
        os.makedirs(tree, exist_ok=True)
        done = _git(["init", "--quiet", tree], cwd=area, env=env)
        if done.returncode != 0:
            return None, (done.stdout + done.stderr).strip()[-300:]
        return tree, None

    try:
        done = _git(["init", "--bare", "--quiet", bare], cwd=area, env=env)
        if done.returncode != 0:
            return answer("probe_area_failed",
                          (done.stdout + done.stderr).strip()[-300:])
        ident = ["-c", "user.name=bvh-probe", "-c",
                 "user.email=bvh-probe@example.invalid"]
        for index, (rule, text) in enumerate(bad):
            leg = "bad-%d" % (index + 1,)
            leg_work, failure = prepare(leg)
            if failure is not None:
                return answer("probe_area_failed", failure)
            # the file's name is assembled too: a hook cannot look for it
            name = "probe-%s.txt" % synthetic_secret()
            forged = os.path.join(leg_work, name)
            with open(forged, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            _git(ident + ["add", name], cwd=leg_work, env=env)
            _git(ident + ["commit", "-qm", "bvh probe: %s" % (rule,)],
                 cwd=leg_work, env=env)
            code, out, err, problem = push(leg, leg_work)
            if problem == "timeout":
                return answer("probe_timeout",
                              "the hook ran longer than %ss on the %s push and "
                              "was killed with its tree" % (limit, rule))
            if code == 0 or landed(leg):
                return answer("hook_did_not_refuse",
                              "the %s commit was accepted by the hook; the "
                              "project's gate refuses that text" % (rule,))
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
        _git(ident + ["commit", "-qm", "bvh probe: history, %s" % (rule,)],
             cwd=history_work, env=env)
        clean_name = "probe-%s.txt" % synthetic_secret()
        with open(os.path.join(history_work, clean_name), "w", encoding="utf-8",
                  newline="") as handle:
            handle.write(clean_body)
        _git(ident + ["add", clean_name], cwd=history_work, env=env)
        _git(ident + ["commit", "-qm", "bvh probe: history, clean"],
             cwd=history_work, env=env)
        code, out, err, problem = push("history", history_work)
        if problem == "timeout":
            return answer("probe_timeout",
                          "the hook ran longer than %ss on the history push and "
                          "was killed with its tree" % limit)
        if code == 0 or landed("history"):
            return answer("hook_did_not_refuse",
                          "a bad commit buried under a clean tip was accepted: "
                          "the hook read the tip only")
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
        _git(ident + ["commit", "-qm", "bvh probe: clean"], cwd=clean_work,
             env=env)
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


def _git_answer(argv, cwd):
    """(code, bytes, text-error): git's own answer, with its failure named."""
    try:
        run = subprocess.run(["git", *argv], cwd=cwd, capture_output=True,
                             timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, b"", "%s: %s" % (type(exc).__name__, exc)
    return run.returncode, run.stdout, (run.stderr or b"").decode(
        "utf-8", "replace").strip()


def _git_text(argv, cwd):
    code, out, err = _git_answer(argv, cwd)
    if code != 0:
        return None, err
    return out.decode("utf-8", "replace").strip(), None


def _remote_glob(remote):
    """(glob, why) for the refs a push's own remote holds, or all of them.

    git gives the hook the remote's **name** as its first argument. Only that
    remote's refs may be excluded: history already on another remote (a private
    one) is new to this one and must be read. A push to a bare URL has no name
    here, and reading the whole history is not affordable — this repository's
    1784 commits did not finish a full-history scan in 300 s — so that one case
    excludes every remote and is named as a limit.
    """
    if not remote or not remote.strip():
        return "refs/remotes/*", "a push with no remote name: every remote's refs"
    name = remote.strip()
    if any(char in name for char in "/\\:"):
        return "refs/remotes/*", "a push with no remote name: every remote's refs"
    return "refs/remotes/%s/*" % (name,), None


def _pushed_commits(repo, local_sha, remote_sha, remote=None):
    """The commits this push brings, by git's own answer — never "nothing".

    What a push brings is what **that** remote does not have: the commits are
    `rev-list <local> --not [<remote_sha>] --remotes=<name>`, so a known
    remote_sha is excluded as well as the remote's own refs — a branch the same
    remote already holds, merged in, is not read again as if this push carried
    it. An all-zero remote_sha (a new ref) or one this repository does not have
    takes only the remote's refs out (all of them for a push with no name, the
    named limit above).
    """
    known = False
    if remote_sha and remote_sha not in _ZERO:
        code, _out, _err = _git_answer(["cat-file", "-e", remote_sha], repo)
        known = code == 0
    if known:
        listing, err = _git_text(["rev-list", "%s..%s" % (remote_sha, local_sha)],
                                 repo)
    else:
        known = False
    argv = ["rev-list", local_sha, "--not"]
    if known:
        argv.append(remote_sha)
    name = (remote or "").strip()
    if name and not any(char in name for char in "/\\:"):
        argv.append("--remotes=%s" % (name,))
    else:
        argv.append("--remotes")
    listing, err = _git_text(argv, repo)
    if listing is None:
        return None, err
    return [line for line in listing.splitlines() if line], None


GITLINK_MODE = "160000"


def _raw_rows(repo, argv):
    """({path: (blob, mode)}, gitlinks, error) from `diff-tree --raw -z`."""
    code, raw, err = _git_answer(argv, repo)
    if code != 0:
        return None, 0, err
    pieces = raw.decode("utf-8", "surrogateescape").split("\0")
    rows, gitlinks = {}, 0
    index = 0
    while index + 1 < len(pieces):
        header, path = pieces[index], pieces[index + 1]
        index += 2
        if not header.startswith(":"):
            continue
        fields = header[1:].split()
        if len(fields) < 5:
            continue
        src_sha, dst_mode, dst_sha, status = (fields[2], fields[1], fields[3],
                                              fields[4])
        if status.startswith("D"):
            continue
        rows[path] = (dst_sha, dst_mode, src_sha)
    return rows, gitlinks, None


def _commit_rows(repo, commit):
    """(blob, path) for the files a commit introduces, gitlinks counted.

    A commit of one parent adds what differs from that parent. A **merge** adds
    only what differs from **every** parent — the resolution; a branch merged in
    that the remote already holds is not read again, and a secret written in the
    merge itself still is. Submodule entries (mode 160000) have no blob: they are
    counted, not read. `-z` keeps a name with a space or a non-ASCII letter whole.
    """
    listing, why = _git_text(["rev-list", "--parents", "-n", "1", commit], repo)
    if listing is None:
        return None, 0, why
    parents = listing.split()[1:]
    if len(parents) > 1:
        # `diff-tree <merge>` prints nothing for a merge without -m/-c; the
        # first parent is the tree the pushed branch stands on
        base = ["diff-tree", "-r", "--no-commit-id", "--no-renames", "--raw",
                "-z", parents[0], commit]
    else:
        base = ["diff-tree", "-r", "--root", "--no-commit-id", "--no-renames",
                "--raw", "-z", commit]
    rows, _counted, why = _raw_rows(repo, base)
    if rows is None:
        return None, 0, why
    if len(parents) > 1:
        for parent in parents[1:]:
            other, _counted, why = _raw_rows(repo, ["diff-tree", "-r",
                                                    "--no-commit-id",
                                                    "--no-renames", "--raw",
                                                    "-z", parent, commit])
            if other is None:
                return None, 0, why
            for path in list(rows):
                blob = rows[path][0]
                theirs = other.get(path)
                if theirs is None or theirs[2] == blob:
                    # unchanged from that parent: the merge brought nothing here
                    del rows[path]
    picked, gitlinks = [], 0
    for path, (blob, mode, _src) in rows.items():
        if mode == GITLINK_MODE:
            gitlinks += 1
            continue
        picked.append((blob, path))
    return picked, gitlinks, None


def _cat_file_batch(repo, shas):
    """{sha: bytes} from one `git cat-file --batch`; a missing object is named."""
    if not shas:
        return {}, []
    try:
        process = subprocess.Popen(["git", "cat-file", "--batch"], cwd=repo,
                                   stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
    except OSError as exc:
        return {}, ["git cat-file cannot start (%s)" % (type(exc).__name__,)]
    payload = ("\n".join(shas) + "\n").encode("utf-8")
    out, err = process.communicate(payload, timeout=600)
    bodies, problems = {}, []
    stream = out
    while stream:
        end = stream.find(b"\n")
        if end < 0:
            break
        header = stream[:end].decode("utf-8", "replace").split()
        stream = stream[end + 1:]
        if len(header) < 3 or header[-1] in ("missing", "ambiguous"):
            problems.append("an object cannot be read (%s)"
                            % (" ".join(header[:2]) or "no header",))
            continue
        size = int(header[2])
        bodies[header[0]] = stream[:size]
        stream = stream[size + 1:]
    text = (err or b"").decode("utf-8", "replace").strip()
    if process.returncode != 0 and text:
        problems.append("git cat-file ended %s: %s"
                        % (process.returncode, text[-200:]))
    return bodies, problems


def prepush_command(repo, stream, remote=None):
    """The pre-push gate: every commit a push brings, read as blobs, scanned.

    git feeds the refs on stdin (`<local ref> <local sha> <remote ref>
    <remote sha>`) and gives the hook the remote's name as its first argument.
    The answer is the project's own scan of what those refs carry — the commits'
    content, not the working tree, not the tip, not a file name. Only the pushed
    remote's own refs are excluded, so history that is merely already on another
    remote is read. A push to a bare URL has no name to read: every configured
    remote's refs are excluded (`--not --remotes`), so a commit any of them
    already carries is not read again — the one named case where the scan is
    narrower, never wider. A submodule entry has no blob: it is counted, not
    read. Anything that cannot be read refuses by name.
    """
    engine = _scan()
    scanned, commits, rules, hits, gitlinks = set(), 0, set(), 0, 0
    problems = []
    batches = []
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
        if local_sha in _ZERO:
            continue
        commit, why = _git_text(["rev-parse", "--verify", "--quiet",
                                 "%s^{commit}" % local_sha], repo)
        if commit is None:
            problems.append("the pushed object %s does not name a commit (%s)"
                            % (local_sha, why))
            continue
        listing, why = _pushed_commits(repo, commit, remote_sha, remote=remote)
        if listing is None:
            problems.append("the commits of %s cannot be listed (%s)"
                            % (commit, why))
            continue
        for one in listing:
            commits += 1
            rows, counted, why = _commit_rows(repo, one)
            gitlinks += counted or 0
            if rows is None:
                problems.append("%s cannot be read (%s)" % (one, why))
                continue
            for blob, _path in rows:
                if blob in scanned:
                    continue
                scanned.add(blob)
                batches.append(blob)
    bodies, unreadable = _cat_file_batch(repo, batches)
    problems.extend(unreadable)
    for blob in batches:
        if blob not in bodies:
            problems.append("blob %s cannot be read" % (blob,))
            continue
        result = engine.scan_text(bodies[blob])
        rules.update(result.rules)
        hits += result.hits
    if rules:
        code = SCAN_REFUSED
    elif problems:
        code = SCAN_UNREADABLE
    else:
        code = None
    return {"schema": "bvh.hooks-scan/1", "ok": code is None, "code": code,
            "remote": remote or None, "excluded": _remote_glob(remote)[0],
            "excluded_why": _remote_glob(remote)[1],
            "commits": commits, "blobs": len(scanned), "gitlinks": gitlinks,
            "rules": sorted(rules), "hits": hits, "problems": problems}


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
                        help="the remote's name as git gave the hook; only its "
                             "own refs are excluded")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        if args.pre_push:
            document = prepush_command(args.repo or os.getcwd(), sys.stdin,
                                       remote=args.remote)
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
            body, code, detail = record_problem(args.repo, hook=args.hook,                                                path=args.record_path)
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
    sys.exit(main())
