"""Install the model-proctor harness durably (idempotent).

- Copies the delegate wrapper files to C:\\Tools\\model-proctor\\
- Copies runner/runner.py, runner/pilot.py and evals/pricing.yaml to
  C:\\Tools\\model-proctor\\ (MVP-001 control plane + the metering inputs the
  installed SKILL.md's `record --pricing` step needs; without pricing.yaml
  that step resolves a RELATIVE path and fails for any leader not sitting in
  the repo root, which is the whole point of installing to C:\\Tools)
- ACL-hardens the installed agents.json (Administrators: full, current user: read)
  so a compromised worker cannot rewrite the trusted command config.
  agents.json is machine-local and deliberately untracked; if absent it is
  skipped — regenerate it from agents.example.json per delegate/README.md.
- Installs the model-proctor skill to %USERPROFILE%\\.kimi-code\\skills\\
- Verifies afterwards that every path the installed skill instructs a leader to
  run actually exists.

Idempotent in OUTCOME, not a no-op: every file is rewritten each run. Re-running
as the same non-elevated user is supported — the hardened agents.json is skipped
when unchanged, and write access is restored before overwriting when it differs.

Because rewriting is the destructive step, it is guarded. Every run records what
it installed in C:\\Tools\\model-proctor\\install-manifest.json (target filename
-> sha256). At the START of the next run, a target that differs from BOTH the repo
source AND its manifest hash is content this installer never wrote and no commit
accounts for: a local patch. The run prints it, refuses to overwrite it, and exits
3. There is one way past — `--force` — because the failure this prevents is
silent, and silent is the whole problem: an installed runner.py had been extended
locally with commands that existed in no commit, and the next install would have
replaced the file without a word.
"""
import argparse
import difflib
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KIMI = ROOT / "harnesses" / "kimi-code"     # Kimi harness sources


def _paths():
    """core/paths.py — the one write-path source (STO-1)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("paths", ROOT / "core" / "paths.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TOOL_DIR = Path(_paths().get("tools"))
ICACLS = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                      "System32", "icacls.exe")

DELEGATE_FILES = ["delegate.py", "killauthority.py", "catalog.py",
                  "seat_override.py", "agents.example.json", "README.md",
                  "heartbeat.py", "stall_guard.py"]
# (base, subdir, filename) copied flat into TOOL_DIR. The base is explicit
# because runner/ lives under the harness while core/ and evals/ stay at the
# repo root. task_schema.py is the shared M0 schema (#83): the installed
# runner resolves it as a sibling (see runner._task_schema). catalog.py is
# the live-harness-catalog lister (#96). timeout_stack.py is the shared
# sizing authority (#108): the installed runner resolves it as a sibling
# (see runner._timeout_stack).
RUNNER_FILES = [(KIMI, "runner", "runner.py"), (KIMI, "runner", "pilot.py"),
                (ROOT, "core", "task_schema.py"),
                (ROOT, "core", "timeout_stack.py"),
                (ROOT, "core", "paths.py"),
                # S1b: the delegate seals its child env with these
                # (scan_engine) and seeds the pinned skills with these
                # (skill_pins). preflight.py and versions.lock.json are
                # installed so the launch preflight (RUN-1) can run from the
                # flat layout; S10's launcher is what calls it, and nothing
                # calls it from this installer.
                (ROOT, "core", "scan_engine.py"),
                (ROOT, "core", "skill_pins.py"),
                (ROOT, "core", "preflight.py"),
                # PLN-4: the runner's managed mode verifies an assignment from
                # its text; assignment.py imports interfaces.py, which imports
                # state_schema.py, so the three travel together.
                (ROOT, "core", "assignment.py"),
                (ROOT, "core", "interfaces.py"),
                (ROOT, "core", "state_schema.py"),
                (ROOT, "evals", "pricing.yaml"),
                (ROOT, "", "versions.lock.json")]
# The advancement gate and the files its loopctl needs, installed flat into
# <tool-dir>/loop/ (the layout the hook and loopctl resolve beside themselves).
# Sources are scattered: hooks/, loop/, wirewatch/, core/, scripts/.
LOOP_FILES = [(KIMI, "hooks", "proctor_advancement_gate.ps1"),
              (KIMI, "loop", "loopctl.py"), (KIMI, "loop", "loop_spec.py"),
              (KIMI, "loop", "template.md"), (KIMI, "wirewatch", "evaluator.py"),
              (ROOT, "scripts", "extract_log.py"),
              (ROOT, "core", "wire_triggers.py"), (ROOT, "core", "decisions.py"),
              (ROOT, "core", "paths.py"),
              # S2-P12: the loop's store mode. The gate asks loopctl, loopctl
              # asks loop_state, and the client half of loop_state reads the
              # snapshot through state_service; its governor half (the ledger)
              # is imported lazily and lives in the governor's release.
              (ROOT, "core", "loop_state.py"),
              (ROOT, "core", "state_service.py"),
              (ROOT, "core", "interfaces.py"),
              (ROOT, "core", "state_schema.py")]
SKILLS = ("model-proctor",)
# Everything the installed SKILL.md tells a leader to invoke or pass.
REQUIRED_AFTER_INSTALL = ["runner.py", "delegate.py", "killauthority.py", "catalog.py",
                          "seat_override.py", "task_schema.py", "timeout_stack.py",
                          "paths.py", "scan_engine.py", "skill_pins.py",
                          "preflight.py", "versions.lock.json", "pricing.yaml",
                          "heartbeat.py", "stall_guard.py",
                          "assignment.py", "interfaces.py", "state_schema.py"
                          ] + [f"loop/{name}" for _b, _s, name in LOOP_FILES]
MANIFEST_NAME = "install-manifest.json"
# Distinct from 1 (incomplete install) so a caller can tell a refusal from a
# failure without parsing stdout.
REFUSED_LOCAL_PATCH = 3


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _targets():
    """(target filename, repo source) for every file this installer overwrites.

    agents.json is deliberately absent. It is machine-local and edited on the
    machine (a seat added, a model id retargeted), so differing from the repo's
    untracked copy is its normal state, not a lost patch. Its copy and ACL path
    are untouched and stay outside this guard.
    """
    targets = [(name, KIMI / "delegate" / name) for name in DELEGATE_FILES]
    targets += [(name, base / subdir / name) for base, subdir, name in RUNNER_FILES]
    targets += [(f"loop/{name}", base / subdir / name) for base, subdir, name in LOOP_FILES]
    return targets


def read_manifest(tool_dir):
    """The {filename: sha256} recorded by the last install; {} when absent.

    A missing or corrupt manifest is not fatal: an unrecorded hash simply cannot
    match, so the guard can only get more conservative, never less.
    """
    try:
        data = json.loads((Path(tool_dir) / MANIFEST_NAME)
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_manifest(tool_dir, names):
    """Record what this run installed. Sorted and undated, so two runs that
    install identical bytes produce an identical file — the re-install stays
    provably idempotent."""
    manifest = {name: _sha256(Path(tool_dir) / name) for name in names}
    (Path(tool_dir) / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def local_patches(tool_dir, targets, manifest):
    """Installed files that are neither the repo source nor the last install.

    Three states are legitimate and must NOT refuse:
      - target absent           -> fresh install; nothing to lose
      - target == repo source   -> content already in the repo; nothing to lose
      - target == manifest hash -> written by a previous install and the repo has
                                   since moved on, so this is a normal re-install
    Anything else is a difference this installer did not produce and no commit
    accounts for.
    """
    found = []
    for name, src in targets:
        dst = Path(tool_dir) / name
        if not dst.is_file():
            continue
        digest = _sha256(dst)
        if digest == _sha256(src) or digest == manifest.get(name):
            continue
        found.append((name, dst, src))
    return found


def _diff_preview(dst, src, limit=20):
    """Bounded unified diff of installed vs repo source, so the refusal shows
    what is at stake instead of only naming a file."""
    def read(path):
        return path.read_text(encoding="utf-8", errors="replace").splitlines()

    diff = list(difflib.unified_diff(read(src), read(dst),
                                     fromfile=f"repo/{src.name}",
                                     tofile=f"installed/{dst.name}",
                                     lineterm="", n=1))
    return diff[:limit], max(0, len(diff) - limit)


def _icacls(*args):
    return subprocess.run([ICACLS, *args], capture_output=True, text=True)


# Broad principals that must not retain access to the roster, given as SIDs.
# Names are localised -- a German Windows says "Authentifizierte Benutzer" --
# and SIDs are not. Same reason ICACLS itself is resolved by absolute path.
_BROAD_SIDS = {
    "*S-1-1-0": "Everyone",
    "*S-1-5-11": "Authenticated Users",
    "*S-1-5-32-545": "Users",
    # full owner rights let the account rewrite the file it is judged by
    "*S-1-3-4": "OWNER RIGHTS",
}


def harden_acl(path, principal):
    """Lock a file to Administrators:F + principal:R. Yields report lines.

    `/inheritance:r` removes INHERITED ACEs only. An installed roster that
    already carries EXPLICIT permissive entries -- which is the state of every
    previously-installed agents.json -- keeps them, and `/grant:r` replaces
    only the named principal's entry. Observed live: after the corrected
    #47 call, `NT AUTHORITY\\Authenticated Users:(M)` was still present and
    icacls reported "Successfully processed 1 files". The roster stayed
    writable by any authenticated account while the installer printed
    "ACL hardened". So remove the broad principals by name first.

    Then verify, because a hardening step that cannot confirm its own result
    is what produced both this bug and #47.
    """
    path = str(path)
    # /remove:g on an absent principal is a no-op, so this is safe to run
    # unconditionally and needs no pre-check.
    _icacls(path, "/remove:g", *_BROAD_SIDS)
    r = _icacls(path, "/inheritance:r",
                "/grant:r", "Administrators:F",
                "/grant:r", f"{principal}:R")
    if r.returncode != 0:
        yield f"WARNING: icacls failed: {r.stdout} {r.stderr}"
        return

    check = _icacls(path)
    acl = (check.stdout or "").lower()
    # Match the ACE form "PRINCIPAL:(PERMS)", not the bare name. icacls echoes
    # the file path first, and a path under C:\Users would otherwise match
    # "Users" and report a leak that is not there.
    leaked = [name for name in _BROAD_SIDS.values()
              if f"{name.lower()}:(" in acl]
    if leaked:
        yield (f"WARNING: agents.json still grants {leaked} — NOT hardened. "
               f"ACL:\n{acl}")
    else:
        yield f"agents.json ACL hardened (Admins:F, {principal}:R)"


def _governor():
    """`packages/arguspilot/gov/install_release.py` -- the governor's own installer (S7a).

    Loaded by path: the governor's installer is not a flat-install file, and this
    script stays the one entry point for both installs (ruling R-S2-4: the
    installer goes here or into the governor's package, and no new file lands in
    `scripts/`).
    """
    import importlib.util
    path = ROOT / "packages" / "arguspilot" / "gov" / "install_release.py"
    if not path.is_file():
        raise SystemExit(f"install.py: no governor installer at {path} "
                         "(the flat install carries no governor release)")
    spec = importlib.util.spec_from_file_location("_governor_install", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -- the pre-push hook into a project that is not this repository (CTL-4) -----
HOOK_NAME = "pre-push"
HOOK_REFUSED = 3


class HooksRefused(Exception):
    """A hook that would be overwritten, or a project this command cannot serve."""

    def __init__(self, code, detail, **extra):
        self.code = code
        self.detail = detail
        self.extra = extra
        super().__init__("%s: %s" % (code, detail))


def _git(project, *args):
    return subprocess.run(["git", "-C", str(project)] + list(args),
                          capture_output=True, text=True)


def install_hooks(project, harness=None):
    """The hook and both settings into one project, and the hook checked at the end.

    The project is any clone, this repository or another; the harness is the
    folder that holds `core/hooks_check.py` and `.githooks/pre-push` (this
    checkout by default). The command writes the hook once, sets
    `core.hooksPath` and `bvh.harness`, and finishes with `hooks_check`'s own
    answer — the check is the last thing it runs, so a hook that is not in force
    is a refusal and not a line in a log.

    A hook the project already has is never overwritten: a `core.hooksPath` that
    names another folder, a `.git/hooks/pre-push` the project relies on, and a
    `.githooks/pre-push` holding other bytes are each refused by name, before
    anything is written.
    """
    project = Path(project).absolute()
    harness = Path(harness).absolute() if harness is not None else ROOT
    source = harness / ".githooks" / HOOK_NAME
    scan = harness / "core" / "hooks_check.py"
    missing = [str(one) for one in (source, scan) if not one.is_file()]
    if missing:
        raise HooksRefused(
            "harness_incomplete",
            "the harness folder %s holds no %s" % (harness, ", ".join(missing)))
    if not project.is_dir():
        raise HooksRefused("not_a_project",
                           "%s is not a folder" % (project,))
    inside = _git(project, "rev-parse", "--git-dir")
    if inside.returncode != 0:
        raise HooksRefused("not_a_project",
                           "%s is not a git checkout: %s"
                           % (project, (inside.stderr or "").strip()[:200]))
    git_dir = Path(inside.stdout.strip())
    if not git_dir.is_absolute():
        git_dir = project / git_dir
    target = project / ".githooks" / HOOK_NAME
    wanted = source.read_bytes()
    value = _git(project, "config", "--get", "core.hooksPath")
    configured = (value.stdout or "").strip() if value.returncode == 0 else ""
    if configured and configured not in (".githooks",
                                        str(project / ".githooks")):
        raise HooksRefused(
            "hooks_path_in_use",
            "%s sets core.hooksPath to %r; this hook would shadow the project's "
            "own hooks, so nothing was written" % (project, configured),
            setting="core.hooksPath", value=configured)
    default_hook = git_dir / "hooks" / HOOK_NAME
    if not configured and default_hook.is_file():
        raise HooksRefused(
            "hook_already_installed",
            "%s holds a %s of the project's own; setting core.hooksPath would "
            "stop it running, so nothing was written"
            % (default_hook, HOOK_NAME), hook=str(default_hook))
    if target.is_file() and target.read_bytes() != wanted:
        raise HooksRefused(
            "hook_present_other",
            "%s holds another hook; this command does not overwrite a hook a "
            "project already has" % (target,), hook=str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        target.write_bytes(wanted)
        try:
            os.chmod(str(target), 0o755)
        except OSError:
            pass                       # Windows has no executable bit
    settings = {}
    if configured != ".githooks":
        wrote = _git(project, "config", "core.hooksPath", ".githooks")
        if wrote.returncode != 0:
            raise HooksRefused("setting_refused", "core.hooksPath cannot be set: "
                               "%s" % (wrote.stderr or "").strip()[:200])
        settings["core.hooksPath"] = ".githooks"
    wrote = _git(project, "config", "bvh.harness", str(harness))
    if wrote.returncode != 0:
        raise HooksRefused("setting_refused", "bvh.harness cannot be set: %s"
                           % (wrote.stderr or "").strip()[:200])
    settings["bvh.harness"] = str(harness)
    check = subprocess.run([sys.executable, str(scan), "--repo", str(project),
                            "--hook", HOOK_NAME],
                           capture_output=True, text=True)
    try:
        report = json.loads(check.stdout)
    except ValueError:
        report = {"ok": False,
                  "code": "check_unreadable",
                  "detail": (check.stdout + check.stderr)[-400:]}
    return {"verb": "hooks", "project": str(project), "harness": str(harness),
            "hook": str(target), "settings": settings, "check": report,
            "ok": bool(report.get("ok"))}


def _hooks_command(project, harness):
    """One JSON document, one exit code: 0 in force, 1 not, 3 refused."""
    try:
        body = install_hooks(project, harness)
    except HooksRefused as exc:
        print(json.dumps({"verb": "hooks", "ok": False, "code": exc.code,
                          "detail": exc.detail, **exc.extra},
                         indent=2, sort_keys=True))
        return HOOK_REFUSED
    print(json.dumps(body, indent=2, sort_keys=True))
    return 0 if body["ok"] else 1


def main(argv=()):
    """Install. `argv` holds the flag list only (see `__main__`); the default
    keeps `main()` callers — the test suites — from inheriting unittest's own
    argv."""
    argv = list(argv)
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="Install the model-proctor harness into C:\\Tools\\model-proctor.")
    parser.add_argument(
        "--force", action="store_true",
        help="overwrite installed files that differ from both the repo source and "
             f"{MANIFEST_NAME}, destroying uncommitted local patches")
    parser.add_argument(
        "--tool-dir", type=Path, default=None,
        help="install the tools here instead of C:\\Tools\\model-proctor "
             "(CI and smoke runs; nothing is written to the default)")
    parser.add_argument(
        "--skills-dir", type=Path, default=None,
        help="install skills here instead of %%USERPROFILE%%\\.kimi-code\\skills")
    parser.add_argument(
        "--governor-release", default=None, metavar="REVISION",
        help="export, lock and authorize one governor release from this revision "
             "(the governor's own install; only --gov-root is written)")
    parser.add_argument(
        "--gov-root", type=Path, default=None,
        help="with --governor-release: the governor root to install under")
    parser.add_argument(
        "--repo-root", type=Path, default=None,
        help="with --governor-release: the checkout the release is cut from")
    parser.add_argument(
        "--principal", default=None,
        help="with --governor-release: the login the release is locked against")
    parser.add_argument(
        "--runtime", type=Path, default=None,
        help="with --governor-release: the interpreter to copy into the release "
             "(default: the running one)")
    parser.add_argument(
        "--project", type=Path, default=None,
        help="with --governor-release: the project's own config (CFG-1); its "
             "bytes' hash is recorded with it")
    parser.add_argument(
        "--credentials", type=Path, default=None,
        help="with --governor-release: the machine-local mapping (a JSON file "
             "naming the profile and the argv that prints each credential)")
    parser.add_argument(
        "--transports", type=Path, default=None,
        help="with --governor-release: a JSON file naming this machine's "
             "transports (module:attr)")
    parser.add_argument(
        "--tracker", type=Path, default=None,
        help="with --governor-release: a JSON file with the tracker's own names "
             "(tracker_site https://<label>.atlassian.net, tracker_account, "
             "tracker_credential_profile) -- the shipped REST v3 tracker, never "
             "a transport factory")
    parser.add_argument(
        "--settings", type=Path, default=None,
        help="with --governor-release: a JSON file of the governor settings an "
             "owner sets (targets, page_ticket, roster, cap, ...)")
    parser.add_argument(
        "--state-root", type=Path, default=None,
        help="with --governor-release: the state root the init record, the store "
             "and the spool live in — the one `arguspilot init --state` was run "
             "on (default: <gov-root>/state)")
    parser.add_argument(
        "--family", default=None, choices=("kimi-code", "fake"),
        help="with --governor-release: the adapter family the first tick wires; "
             "`fake` is a fixture's governor and needs no transports")
    parser.add_argument(
        "--hooks", type=Path, default=None, metavar="PROJECT",
        help="put the pre-push hook and both settings into this project, then "
             "check the hook; nothing else is written (a hook the project "
             "already has is refused, never overwritten)")
    parser.add_argument(
        "--harness", type=Path, default=None, metavar="FOLDER",
        help="with --hooks: the folder holding core/hooks_check.py and "
             ".githooks/pre-push (default: this checkout)")
    parser.add_argument(
        "--no-first-tick", action="store_true",
        help="with --governor-release: build and authorize the release, do not "
             "run its first tick (a fixture's path; the shipped path runs it)")
    args = parser.parse_args(list(argv))
    if args.hooks is not None:
        return _hooks_command(args.hooks, args.harness)
    if args.governor_release:
        if args.gov_root is None:
            parser.error("--governor-release needs --gov-root")
        governor = _governor()
        forwarded = ["--governor-release", args.governor_release,
                     "--gov-root", str(args.gov_root)]
        if args.repo_root is not None:
            forwarded += ["--repo-root", str(args.repo_root)]
        if args.principal is not None:
            forwarded += ["--principal", args.principal]
        if args.runtime is not None:
            forwarded += ["--runtime", str(args.runtime)]
        if args.project is not None:
            forwarded += ["--project", str(args.project)]
        if args.credentials is not None:
            forwarded += ["--credentials", str(args.credentials)]
        if args.transports is not None:
            forwarded += ["--transports", str(args.transports)]
        if args.tracker is not None:
            forwarded += ["--tracker", str(args.tracker)]
        if args.settings is not None:
            forwarded += ["--settings", str(args.settings)]
        if args.state_root is not None:
            forwarded += ["--state-root", str(args.state_root)]
        if args.family is not None:
            forwarded += ["--family", args.family]
        if args.no_first_tick:
            forwarded += ["--no-first-tick"]
        return governor.main(forwarded)
    tool_dir = args.tool_dir or TOOL_DIR
    skills_dir = args.skills_dir or Path(_paths().get("skills"))

    targets = _targets()
    # The one write-path source: every destination this installer touches is
    # resolved first. tool_dir/skills_dir ARE the roots this run declares (the
    # default comes from paths; --tool-dir/--skills-dir name another), so they
    # are passed as the owner's explicit roots -- a worker has neither the role
    # nor the override.
    paths_mod = _paths()
    explicit = (tool_dir, skills_dir)
    for name, _src in targets:
        paths_mod.resolve("install", tool_dir / name, role=paths_mod.ROLE_OWNER,
                          explicit_roots=explicit)
    paths_mod.resolve("write", tool_dir / MANIFEST_NAME, role=paths_mod.ROLE_OWNER,
                      explicit_roots=explicit)
    paths_mod.resolve("install", skills_dir / SKILLS[0] / "SKILL.md",
                      role=paths_mod.ROLE_OWNER, explicit_roots=explicit)
    manifest = read_manifest(tool_dir)
    patches = local_patches(tool_dir, targets, manifest)
    if patches and not args.force:
        print("REFUSED: these installed files differ from both the repo source and "
              f"{MANIFEST_NAME}, so they hold content that exists in no commit. "
              "Overwriting them would delete it:")
        for _name, dst, src in patches:
            print(f"\n  {dst}")
            diff, omitted = _diff_preview(dst, src)
            for line in diff:
                print(f"    {line}")
            if omitted:
                print(f"    ... {omitted} more diff lines")
        if not manifest:
            print(f"\nNo {MANIFEST_NAME} exists yet, so nothing installed before "
                  "this run can be recognised as the installer's own output.")
        print("\nCommit or file the patch first, then re-run. If the diff above is "
              "only a newer repo — or an install made before this guard existed — "
              "overwriting loses nothing: install.py --force")
        return REFUSED_LOCAL_PATCH

    tool_dir.mkdir(parents=True, exist_ok=True)
    for name in DELEGATE_FILES:
        shutil.copy2(KIMI / "delegate" / name, tool_dir / name)
    for base, subdir, name in RUNNER_FILES:
        shutil.copy2(base / subdir / name, tool_dir / name)
    (tool_dir / "loop").mkdir(exist_ok=True)
    for base, subdir, name in LOOP_FILES:
        shutil.copy2(base / subdir / name, tool_dir / "loop" / name)
    # Written from what is actually on disk after the copies, so the next run
    # can tell "a previous install wrote this" from "somebody patched it".
    write_manifest(tool_dir, [name for name, _src in targets])
    print(f"copied delegate + runner files to {tool_dir} "
          f"(recorded in {MANIFEST_NAME})")

    agents_dst = tool_dir / "agents.json"
    agents_src = KIMI / "delegate" / "agents.json"
    if agents_src.is_file():
        domain = os.environ.get("USERDOMAIN", "")
        user = os.getlogin()
        principal = f"{domain}\\{user}" if domain else user
        # The hardening below leaves the current user with R, so a second run's
        # copy2 would raise PermissionError against its own previous run. Skip
        # when the roster is unchanged; restore write first when it is not.
        if agents_dst.is_file() and _sha256(agents_src) == _sha256(agents_dst):
            print("agents.json unchanged — copy skipped, re-hardening ACL")
        else:
            if agents_dst.is_file():
                _icacls(str(agents_dst), "/grant", f"{principal}:(M)")
            shutil.copy2(agents_src, agents_dst)
        for line in harden_acl(agents_dst, principal):
            print(line)
    else:
        print("agents.json not present (untracked, machine-local) — skipped; "
              "regenerate from agents.example.json per delegate/README.md")

    for skill in SKILLS:
        skill_dir = skills_dir / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(KIMI / "skill" / skill / "SKILL.md", skill_dir / "SKILL.md")
        print(f"skill installed to {skill_dir}")

    missing = [n for n in REQUIRED_AFTER_INSTALL if not (tool_dir / n).is_file()]
    if missing:
        print(f"ERROR: install incomplete, missing from {tool_dir}: {missing}")
        return 1

    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
