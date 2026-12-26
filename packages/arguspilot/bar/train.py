"""The governor's call into the merge train, and the two rules S5 adds to it.

The train is `core/merge_train.MergeTrain` (S2's code, unchanged): order,
composition, the derived-file rule, the eject-and-recompose, the no-stale-head
rule. This module does not re-implement any of that — it hands the train the
queue and the base and reads its report. What S5 owns here:

  * the regeneration command runs in an agent lane, never inside the governor:
    a batch that would regenerate while this process is the governor is refused
    (`regenerated_in_governor`), and the test makes such a run fail;
  * a PR merged outside the train (the host's own merge right, where it cannot
    be restricted) is missing from the batch record: it is named
    (`outside_train_merge`) and paged, not silently accepted.

The rest of the plan's train sentences are the train's own tests
(`core/tests/test_merge_train.py`, MRG-3); S5 passes the queue through and says
so in its report rather than repeating them.
"""
import json
import os
import subprocess
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import merge_train as merge_train_module  # noqa: E402
import refusal  # noqa: E402

INTERFACE = "Train"
#: The environment the governor sets for its own process; a lane does not have it.
GOVERNOR_ENV = "BVH_GOVERNOR_PID"


def in_governor(environ=None, pid=None):
    """Is this process the governor's own?"""
    environ = os.environ if environ is None else environ
    marker = str(environ.get(GOVERNOR_ENV) or "").strip()
    if not marker:
        return False
    return marker == str(os.getpid() if pid is None else pid)


def guard_regeneration(environ=None, derived=False):
    """Why a batch may not regenerate here, or `None` when it may."""
    if not derived:
        return None
    if in_governor(environ):
        return refusal.make(
            "regenerated_in_governor", "this process",
            "the derived-file command runs in an agent lane, never inside the "
            "governor")
    return None


def run(train, queue, *, environ=None, derived=False, page=None):
    """Run the train once; the report is the train's own, plus what S5 refuses."""
    stop = guard_regeneration(environ, derived)
    if stop is not None:
        if page is not None:
            page(stop)
        return {"base_ref": getattr(train, "base_ref", ""), "batches": [],
                "landed": [], "ejected": [], "pages": [stop.as_dict()],
                "refused": stop.text(), "runs": 0, "pushes": [],
                "idle": [], "recovered": [], "records": []}
    if callable(queue):
        reader = queue
    else:
        entries = queue_of(queue)
        reader = lambda: entries
    try:
        report = train.run(reader)
    except merge_train_module.TrainRefused as exc:
        return {"base_ref": getattr(train, "base_ref", ""), "batches": [],
                "landed": [], "ejected": [], "pages": [],
                "refused": str(exc), "runs": 0, "pushes": [], "idle": [],
                "recovered": [], "records": []}
    return report


def outside_train(report, open_prs, *, page=None):
    """Merged but not in the batch record: named, and paged where a page is given."""
    landed = set()
    for batch in (report or {}).get("batches") or ():
        for one in batch.get("landed") or ():
            landed.add(int(one) if str(one).isdigit() else one)
    for one in (report or {}).get("landed") or ():
        landed.add(int(one) if str(one).isdigit() else one)
    reasons = []
    for pr in open_prs or ():
        number = int(getattr(pr, "number", 0) or 0)
        if not number or getattr(pr, "state", "") != "merged":
            continue
        if number in landed:
            continue
        reason = refusal.make("outside_train_merge", number,
                              "merged and missing from the batch record")
        reasons.append(reason)
        if page is not None:
            page(reason)
    return tuple(reasons)


def train_for(host, runner, repo, base_ref, **kwargs):
    """The train over the adapters the governor holds: S2's class, not a copy."""
    return merge_train_module.MergeTrain(host, runner, repo, base_ref, **kwargs)


def queue_of(entries):
    """The queue the train reads: documents in, `QueueEntry` out, order kept."""
    out = []
    for one in entries or ():
        if isinstance(one, merge_train_module.QueueEntry):
            out.append(one)
        elif isinstance(one, dict):
            out.append(merge_train_module.QueueEntry(**one))
        else:
            raise refusal.BarRefused("queue_of", ifc.REQUEST_INVALID,
                                     "a queue entry is not an entry or a mapping")
    return tuple(out)


# -- the shipped script, driven from the governor's tick ----------------------
#
# The composition is `core/merge_train.py`'s own CLI: the hook writes the queue
# and reads the report, and re-implements none of it.

SCRIPT = os.path.join(_REPO, "core", "merge_train.py")
MAIN_NAMES = ("main", "refs/heads/main", "origin/main")


def config_problem(body):
    """Why a config's `train` block cannot run, as its own refusal, or None."""
    import refs as refs_module
    if not isinstance(body, dict):
        return refusal.make("train_unwired", "train",
                            "the train block is not an object")
    branch = str(body.get("branch") or "").strip()
    if not branch:
        return refusal.make("train_unwired", "train", "no branch is named")
    try:
        normal = refs_module.normalise(branch, "train")
    except Exception:                              # noqa: BLE001 - unreadable
        return refusal.make("train_unwired", branch,
                            "the branch is not a ref this bar can read")
    if normal in MAIN_NAMES:
        return refusal.make("train_main_refused", normal,
                            "the train merges into an integration branch and "
                            "never into main")
    if not str(body.get("app") or "").strip():
        return refusal.make(
            "train_identity_unknown", "train",
            "the train writes as the governor App and the config names none: "
            "the human account is never the train")
    for name in ("remote", "work", "run_cmd"):
        if not str(body.get(name) or "").strip():
            return refusal.make("train_unwired", name,
                                "the train's %s is not named" % name)
    return None


def queue_document(queue):
    """The queue JSON the shipped script reads: only entries that carry a ref."""
    prs = []
    for one in queue or ():
        if not getattr(one, "ref", ""):
            continue
        prs.append({"number": int(one.number), "ref": str(one.ref),
                    "head_sha": str(getattr(one, "head_sha", "") or "")})
    return {"prs": prs}


def command(body, queue_path, *, python=None):
    """The argv of the shipped script for one tick's queue."""
    argv = [python or sys.executable, SCRIPT,
            "--remote", str(body["remote"]),
            "--work", str(body["work"]),
            "--queue", str(queue_path),
            "--base-ref", str(body["branch"]),
            "--run-cmd", str(body["run_cmd"])]
    if body.get("lease"):
        argv += ["--lease", str(body["lease"])]
    if body.get("land"):
        argv += ["--land"]
    return argv


def run_script(body, queue_path, *, timeout_s=300, environ=None, run=None):
    """Run the shipped train script once, in the foreground; `(report, why)`.

    The governor's tick does not use this: it starts the script and reads the
    report on a later tick (`start_script`/`read_script`). This is the one-shot
    form a CLI or a test uses.
    """
    argv = command(body, queue_path)
    try:
        if run is not None:
            code, stdout, why = run(argv)
        else:
            done = subprocess.run(argv, cwd=_REPO, capture_output=True,
                                  text=True, timeout=timeout_s,
                                  env=dict(os.environ, **(environ or {})))
            code, stdout, why = done.returncode, done.stdout or "", ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "the train script did not answer (%s)" % type(exc).__name__
    return _parsed(code, stdout, why)


def _parsed(code, stdout, why):
    text = (stdout or "").strip()
    try:
        report = json.loads(text)
    except ValueError:
        first = text.splitlines()[0] if text else ""
        return None, ("the train script exited %s: %s"
                      % (code, (first or why or "no report")[:300]))
    return (report, "") if isinstance(report, dict) else (
        None, "the train's report is not an object")


RUN_NAME = "train-run.json"
REPORT_NAME = "train-report.json"


def start_script(body, queue_path, state_root, *, now=None, timeout_s=300,
                 python=None):
    """Start the shipped script and remember it; the tick goes on.

    The process writes its report beside the marker file. Nothing here waits:
    the next tick reads `read_script`, so a train that takes a minute does not
    hold the governor's tick, and a run that outlives its limit is named.
    """
    report_path = os.path.join(state_root, REPORT_NAME)
    argv = command(body, queue_path, python=python)
    with open(report_path, "wb") as sink:
        proc = subprocess.Popen(argv, cwd=_REPO, stdout=sink,
                                stderr=subprocess.STDOUT)
    _write_json(os.path.join(state_root, RUN_NAME),
                {"pid": int(proc.pid), "started_at": float(now or time.time()),
                 "timeout_s": float(timeout_s), "report": report_path})
    return proc


def read_script(state_root, *, now=None, kill=None):
    """`(state, report, why)`: `none`, `running`, `done`, `timeout`, `unreadable`.

    A run that outlived its limit is `timeout`; it is killed only when this
    process holds its handle (`kill(pid)`), because a pid from a marker file may
    be a process this governor did not start.
    """
    marker = os.path.join(state_root, RUN_NAME)
    if not os.path.isfile(marker):
        return "none", None, ""
    try:
        with open(marker, encoding="utf-8-sig") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        return "unreadable", None, "the train's marker cannot be read"
    pid = int(body.get("pid") or 0)
    started = float(body.get("started_at") or 0)
    limit = float(body.get("timeout_s") or 0)
    report_path = str(body.get("report") or "")
    alive = _alive(pid)
    moment = float(now or time.time())
    if alive and limit and moment - started > limit:
        if kill is not None:
            kill(pid)
        _drop(marker)
        return "timeout", None, "the train ran past %ss" % int(limit)
    if alive:
        return "running", None, ""
    _drop(marker)
    if not report_path or not os.path.isfile(report_path):
        return "unreadable", None, "the train ended without a report"
    try:
        with open(report_path, encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError:
        return "unreadable", None, "the train's report cannot be read"
    report, why = _parsed(0, text, "")
    return ("done", report, "") if report is not None else ("unreadable", None, why)


def _alive(pid):
    """Is this pid a running process? Windows needs its own answer.

    `os.kill(pid, 0)` reports a dead pid as alive on Windows, so the platform's
    own `GetExitCodeProcess` decides there; a POSIX host uses the signal-0
    probe. A pid we may not open is not a process we can call ours.
    """
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259          # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _drop(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _write_json(path, body):
    aside = path + ".tmp"
    with open(aside, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(body, sort_keys=True))
    os.replace(aside, path)
