#!/usr/bin/env python3
"""serial_run — CI runs the serial list alone, and states the result (CTL-5 R24).

The plan's rule: a test that fails under load and passes alone is **not** retried
into a pass. The lane puts it on the `serial` list (`docs/controls/serial.json`,
a gate file, each entry naming its ticket and both logs, in a commit); CI then
runs the tests on that list **alone, after the other tests**, and they must pass
there. The red run stays red, the commit that carries the entry gets its own run,
and the gate is not quarantined. A test that also fails alone is a failure.

This command is that CI leg. For every entry it takes **the entry's own commit**
out of git into a scratch folder and runs that one test there, one entry at a
time, so each is the only test of the list in its process; it writes the record
`core/quarantine.py` reads with one row per test:

    {"run_id": ..., "sha": <the entry's commit>, "tree": <that commit's tree>,
     "outcome": "passed" | "failed", "run_alone": true, "log_sha256": ...}

**The record is an artifact, never a file in the branch.** `--out` names a path
outside the checkout, and the CI job names that same path to the gate in
`BVH_SERIAL_RUN`; a record git tracks at the judged commit is refused
(`serial_run_tracked`), because a file the branch carries would decide its own
flip. The record also states the repository head it ran on and the serial
list's own sha256, and the gate compares both with what it judges
(`serial_run_other_head`, `serial_run_other_list`). What still can be forged:
whoever controls the CI job controls the record it writes, and the workflow
file that runs the job is a T3 file (CTL-3), so its edits need a ruling.

Green alone decides the test; red alone is `fails_alone`; no row at all leaves
it `undecided` (`serial_run_alone`), which is where a missing CI leg leaves it.

The list is read through `core/quarantine.py` (a broken list refuses, never reads
as empty), and an empty list is a green no-op -- the harness repository's own
list is empty, because its suites already run one test after another.

`--command` is the target's own test command, with `{test}` where the entry's
test goes (default: `python -m pytest -q {test}`); it runs in the extracted
commit's folder, never in the checkout.

Exit status: 0 every listed test passed, 1 one failed alone, 2 the run could not
be made (a refusal, with its code on stdout).

Stdlib only, Python 3.10.

CLI:
  python core/quarantine.py --history history.json --head <judged sha> \\
      --alone <artifact folder>/serial-run.json
  python core/serial_run.py --repo <repo> --list docs/controls/serial.json \\
      --out <artifact folder>/serial-run.json \\
      --command '["python", "-m", "pytest", "-q", "{test}"]'
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import quarantine  # noqa: E402
import gate_base  # noqa: E402

SCHEMA = "bvh.serial.run/1"
DEFAULT_LIST = quarantine.SERIAL_PATH
DEFAULT_COMMAND = '["python", "-m", "pytest", "-q", "{test}"]'
DEFAULT_TIMEOUT = 1800


class Refused(RuntimeError):
    """The run cannot be made from what was given; `code` is the report's word."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          timeout=300)


def _head(repo):
    done = _git(repo, "rev-parse", "HEAD")
    if done.returncode:
        raise Refused("serial_repo_unreadable",
                      "%s is not a git repository" % repo)
    return done.stdout.decode("utf-8", "replace").strip()


def _exists(repo, commit):
    return _git(repo, "cat-file", "-e", "%s^{commit}" % commit).returncode == 0


def _tree(repo, commit):
    done = _git(repo, "rev-parse", "%s^{tree}" % commit)
    text = done.stdout.decode("utf-8", "replace").strip()
    return text if done.returncode == 0 and text else ""


def _extract(repo, commit, into):
    """The commit's own tree in `into`: read from git, never the checkout."""
    done = _git(repo, "archive", "--format=tar", commit)
    if done.returncode:
        raise Refused("serial_commit_missing",
                      "%s has no commit %s: %s"
                      % (repo, commit,
                         done.stderr.decode("utf-8", "replace").strip()[:200]))
    try:
        with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as tar:
            tar.extractall(into)
    except (tarfile.TarError, OSError) as exc:
        raise Refused("serial_archive_failed",
                      "the commit's tree did not extract: %s"
                      % type(exc).__name__) from None


def _command(template):
    """The target's test command as argv: a JSON array with `{test}` in it.

    Not a shell line: the leg never goes through a shell, and a Windows path in
    a shell line loses its backslashes. `"<program>", "<arg>", ...` and `{test}`
    is replaced by the entry's test before the process starts.
    """
    try:
        parts = json.loads(template)
    except ValueError:
        raise Refused("serial_command_invalid",
                      "the command is not a JSON array of strings: %r"
                      % template) from None
    if not isinstance(parts, list) or not parts or not all(
            isinstance(one, str) and one for one in parts):
        raise Refused("serial_command_invalid",
                      "the command is not a JSON array of strings: %r"
                      % (template,))
    return parts


def _env(scratch):
    env = dict(os.environ)
    env.update(PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
               TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
    return env


def _run_one(repo, entry, command, timeout):
    """Run one entry's test alone, on the commit the entry names."""
    commit = entry["commit"]
    if not _exists(repo, commit):
        raise Refused("serial_commit_missing",
                      "%s holds no commit %r (entry for %s)"
                      % (repo, commit, entry["test"]))
    scratch = Path(tempfile.mkdtemp(prefix="serial-run-"))
    try:
        tree = scratch / "tree"
        tree.mkdir()
        _extract(repo, commit, tree)
        temp = scratch / "temp"
        temp.mkdir()
        argv = [str(one).replace("{test}", entry["test"])
                for one in _command(command)]
        if not argv:
            raise Refused("serial_command_empty",
                          "the command names no program")
        started = time.time()
        try:
            done = subprocess.run(argv, cwd=str(tree), capture_output=True,
                                  timeout=timeout, env=_env(temp))
        except subprocess.TimeoutExpired:
            raise Refused("serial_run_timeout",
                          "%s did not finish in %ds"
                          % (entry["test"], timeout)) from None
        except OSError as exc:
            raise Refused("serial_command_failed",
                          "%s: %s" % (type(exc).__name__, exc)) from None
        text = (done.stdout or b"") + (done.stderr or b"")
        return {"test": entry["test"], "commit": commit, "tree": _tree(repo, commit),
                "outcome": "passed" if done.returncode == 0 else "failed",
                "returncode": done.returncode,
                "seconds": round(time.time() - started, 3),
                "log_sha256": hashlib.sha256(text).hexdigest()}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def run(repo, list_path, command=DEFAULT_COMMAND, timeout=DEFAULT_TIMEOUT,
        head=None):
    """Every entry's own run, one at a time; the record the gate reads.

    `head` is the commit the JOB judges (60): a pull request's checkout is
    GitHub's merge commit, which is not the head the A/B judges, so the job names
    it (`--head`) and it goes into the record. Each entry's own commit must be
    reachable from it — an entry that is not under the judged head is refused by
    name, never run and recorded as if it were.
    """
    repo = Path(repo).resolve()
    entries = quarantine.load_serial(str(Path(list_path).resolve()))
    head = str(head).strip() if head else _head(repo)
    for entry in entries:
        if not _exists(repo, entry["commit"]):
            raise Refused("serial_commit_missing",
                          "the entry for %s names %s, which this repository "
                          "does not hold"
                          % (entry["test"], str(entry["commit"])[:12]))
        inside = _git(repo, "merge-base", "--is-ancestor", str(entry["commit"]),
                      head)
        if inside.returncode != 0:
            raise Refused("serial_entry_not_under_head",
                          "the entry for %s names %s, which is not reachable "
                          "from the judged head %s"
                          % (entry["test"], str(entry["commit"])[:12],
                             head[:12]))
    runs, failures = {}, []
    for index, entry in enumerate(entries):
        one = _run_one(repo, entry, command, timeout)
        runs[one["test"]] = {
            "run_id": "serial:%s:%d" % (str(entry["commit"])[:8], index),
            "sha": entry["commit"], "tree": one["tree"],
            "outcome": one["outcome"], "run_alone": True,
            "returncode": one["returncode"], "seconds": one["seconds"],
            "log_sha256": one["log_sha256"]}
        if one["outcome"] != "passed":
            failures.append(one["test"])
    try:
        digest = hashlib.sha256(Path(list_path).resolve().read_bytes()).hexdigest()
    except OSError:
        digest = ""
    record = {"schema": SCHEMA,
              "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "repo": {"head": head},
              "list": {"path": str(Path(list_path).resolve()), "sha256": digest},
              "runs": runs}
    return record, failures


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run the serial list alone and write the gate's record.")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--list", default=DEFAULT_LIST)
    parser.add_argument("--out", required=True,
                        help="the record's path: an artifact folder the job names, "
                             "outside the checkout (git must never hold it)")
    parser.add_argument("--command", default=DEFAULT_COMMAND)
    parser.add_argument("--head", default=None,
                        help="the commit the job judges (a pull request's "
                             "checkout is a merge commit, not this head); the "
                             "record names it, and every entry's commit must be "
                             "reachable from it. Default: the checkout's HEAD")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    repo = Path(args.repo).resolve()
    list_path = Path(args.list) if os.path.isabs(args.list) \
        else repo / args.list
    out = Path(args.out) if os.path.isabs(args.out) else repo / args.out
    report = {"ok": False, "code": None, "detail": "", "record": None,
              "runs": {}}
    try:
        record, failures = run(repo, list_path, args.command, args.timeout,
                               head=args.head)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                           encoding="utf-8", newline="\n")
        except OSError as exc:
            raise Refused("serial_record_unwritable",
                          "%s: %s" % (out, type(exc).__name__)) from None
    except (Refused, quarantine.QuarantineRefused, gate_base.InputRefused) as exc:
        report.update(code=getattr(exc, "code", "serial_run_refused") or
                      "serial_run_refused",
                      detail=getattr(exc, "detail", str(exc)))
        print(json.dumps(report, indent=2))
        return 2
    report.update(ok=not failures, record=str(out),
                  runs={name: row["outcome"] for name, row in
                        record["runs"].items()})
    print(json.dumps(report, indent=2))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
