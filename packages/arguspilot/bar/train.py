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
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402
import pr_words  # noqa: E402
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


def _batch_numbers(batch):
    """The PR numbers one batch landed, from the record's own fields.

    A batch's `landed` is the verdict word for the batch (`True`), not a list of
    numbers: the numbers are in its `merges`. Reading the word as an iterable
    raised on the first train that really landed.
    """
    names = ("merges",) if isinstance(batch.get("merges"), list) else (
        "landed_numbers",)
    for name in names:
        value = batch.get(name)
        if not isinstance(value, list):
            continue
        out = []
        for one in value:
            if isinstance(one, dict):
                number = one.get("number")
                if number is not None:
                    out.append(number)
            elif isinstance(one, (int, str)) and not isinstance(one, bool):
                out.append(one)
        return out
    return []


def outside_train(report, open_prs, *, page=None):
    """Merged but not in the batch record: named, and paged where a page is given."""
    landed = set()
    for batch in (report or {}).get("batches") or ():
        for one in _batch_numbers(batch):
            landed.add(int(one) if str(one).isdigit() else one)
    for one in (report or {}).get("landed") or ():
        # one entry per batch: the PR numbers of that batch
        group = one if isinstance(one, list) else [one]
        for number in group:
            if isinstance(number, dict):
                number = number.get("number")
            if number is None:
                continue
            landed.add(int(number) if str(number).isdigit() else number)
    reasons = []
    for pr in open_prs or ():
        number = int(getattr(pr, "number", 0) or 0)
        # a merged listing (hosts.MergedPr) states its word on its view; the
        # feed is the merged side now, not the open one
        word = getattr(pr, "state", None)
        if word is None:
            word = getattr(getattr(pr, "view", None), "state", "")
        if not number or not pr_words.is_merged(word):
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
        entry = {"number": int(one.number), "ref": str(one.ref),
                 "head_sha": str(getattr(one, "head_sha", "") or "")}
        run_id = str(getattr(one, "entry_run", "") or "")
        if run_id:
            # MRG-3's rule 1: a PR enters on the run that was green on its own
            # head; without its id the script reads it as "no entry run"
            entry["entry_run"] = run_id
        prs.append(entry)
    return {"prs": prs}


def command(body, queue_path, *, python=None, reconcile_only=False):
    """The argv of the shipped script for one tick's queue.

    One start for every governor child (`core/py_start.start`): the train runs
    with the bytecode prefix and `-B`, so a `__pycache__` entry planted beside
    anything it imports is not read and nothing is written beside its sources
    (STO-1[4]; the child can push with the governor's identity under `--land`).
    `reconcile_only` is the script's own form that settles the records and ends
    (`--reconcile-only`): an empty queue is allowed there and nothing is merged.
    """
    import py_start
    argv = py_start.start(python or sys.executable, SCRIPT,
                          ["--remote", str(body["remote"]),
                           "--work", str(body["work"]),
                           "--queue", str(queue_path),
                           "--records", records_of(body),
                           "--base-ref", str(body["branch"]),
                           "--run-cmd", str(body["run_cmd"])],
                          root=py_start.tree_root(__file__))
    if body.get("lease"):
        argv += ["--lease", str(body["lease"])]
    if body.get("runs"):
        argv += ["--runs", str(body["runs"])]
    if body.get("land"):
        argv += ["--land"]
    if reconcile_only:
        argv += ["--reconcile-only"]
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
#: The report's name is the run's own (`report_name`): one fixed name meant an
#: earlier run's bytes could stand as this run's verdict.
REPORT_NAME = "train-report"
REPORT_TAIL = ".json"
STDERR_TAIL = ".err"
STDERR_PEEK = 300


def report_name(moment, suffix=REPORT_TAIL):
    """The name one run's report is written under: its instant and one allocation.

    A kill leaves the report empty; an earlier run's exact bytes put back at that
    name used to read as this run's own `done`. The marker states the name of the
    file the run it names prints to (`start_script`), and `read_script` reads no
    other. The allocation is a uuid, not this process's pid and a millisecond:
    two starts at one instant in one process were one name, and the second run's
    `open(..., "wb")` truncated the first's report (the reader's defect 12).
    """
    return "%s-%d-%s%s" % (REPORT_NAME, int(float(moment) * 1000),
                           uuid.uuid4().hex, suffix)


#: What a run's own files are called (`report_name`), for the sweep a new start
#: makes: the whole shape, so no other file of this folder is ever taken for one.
CONSUMED_NAME = re.compile(r"%s-\d+-[0-9a-f]{32}(%s|%s)" % (
    re.escape(REPORT_NAME), re.escape(REPORT_TAIL), re.escape(STDERR_TAIL)))


def prune_runs(state_root):
    """The files of runs already consumed: one run's files stay at most.

    A run's files are the report and the stderr of its own (`report_name`). A run
    whose marker is gone was consumed by a tick that read its end, and a start
    finds no marker (`RUN_NAME`) exactly then -- so every report and stderr still
    standing belongs to a run already read, and it goes (the reader's defect 11:
    three ordinary starts made six files and all six stayed).
    """
    for path in glob.glob(os.path.join(str(state_root), REPORT_NAME + "-*")):
        if CONSUMED_NAME.fullmatch(os.path.basename(path)):
            _drop(path)


def start_script(body, queue_path, state_root, *, now=None, timeout_s=300,
                 python=None, starter=None, reconcile_only=False):
    """Start the shipped script and remember it; the tick goes on.

    stdout is the report and stderr is its **own** file: one warning line on
    stderr must not turn a report into rubbish. The child's identity is its pid
    *and its creation time* — a reused pid is another process. The hook passes
    `gov/stop.start`, which joins the child to the kill-on-close job so a kill
    reaches the run command's children too. `reconcile_only` starts the script's
    form that settles the records and ends.
    """
    import interfaces as ifc
    if not os.path.isfile(os.path.join(str(state_root), RUN_NAME)):
        # decision A #6: no marker stands, so every file still here is a run
        # already consumed; the run this starts is the only one whose files stay
        prune_runs(state_root)
    moment = float(now if now is not None else time.time())
    report_path = os.path.join(state_root, report_name(moment))
    stderr_path = os.path.join(state_root, report_name(moment, STDERR_TAIL))
    argv = command(body, queue_path, python=python,
                   reconcile_only=reconcile_only)
    with open(report_path, "wb") as out, open(stderr_path, "wb") as err:
        if starter is not None:
            proc = starter(argv, cwd=_REPO, stdout=out, stderr=err)
        else:
            proc = subprocess.Popen(argv, cwd=_REPO, stdout=out, stderr=err)
    _write_json(os.path.join(state_root, RUN_NAME), {
        "pid": int(proc.pid),
        "created_at": ifc.process_creation_time(int(proc.pid)),
        "started_at": moment,
        "timeout_s": float(timeout_s),
        "report": report_path, "stderr": stderr_path})
    return proc


def _stderr_peek(path):
    """The first line of a run's stderr, bounded: enough to name the fault."""
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.readline().strip()[:STDERR_PEEK]
    except OSError:
        return ""


def _marker_problem(body):
    """Why this marker names no run this governor can read, or "".

    Decision A #3: a marker is a run's own record -- an object with a positive
    pid, a start and the name of the report that run prints to. Valid JSON
    without them is not a run this governor can read: whether the run ended is
    unknown, so the marker is kept and paged like one that cannot be parsed. (An
    empty object used to be consumed as an ended run; an array used to raise
    out of here as a bar-level fault.)
    """
    if not isinstance(body, dict):
        return "it is not an object"
    try:
        pid = int(body.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid <= 0:
        return "it names no process"
    try:
        started = float(body.get("started_at") or 0)
    except (TypeError, ValueError):
        started = 0.0
    if started <= 0:
        return "it names no start"
    if not str(body.get("report") or "").strip():
        return "it names no report"
    return ""


def note_timeout(state_root):
    """The run passed its limit: said before it is ended, for the next tick."""
    marker = os.path.join(str(state_root), RUN_NAME)
    with open(marker, encoding="utf-8-sig") as handle:
        body = json.load(handle)
    _write_json(marker, dict(body, timed_out=True))


def read_script(state_root, *, now=None, alive, kill=None, exit_code=None):
    """`(state, report, why, code)`; the marker stays until the caller forgets it.

    `alive(identity)` is the governor's own rule (`gov/stop.alive`: the creation
    time must match and the process must still be running), and `kill(identity)`
    is its job-object kill — one rule, not a copy here. A run past its limit is
    `timeout`; its marker stays while the process lives, because a restarted
    governor holds no handle, so it neither kills what it did not start nor
    starts a second train beside it. The marker itself is `forget`'s to remove,
    and only the governor's own save may come between: a kill in that window
    used to lose every number the run had landed.
    A report is `done` from exit 0, and -- a governor restarted beside a run it
    did not start holds no exit code for it -- from the report's own verdict,
    which is what the script exits on. The report says done, failed and pages;
    which members landed is the batch records' own word (`landed`).
    """
    import interfaces as ifc
    marker = os.path.join(state_root, RUN_NAME)
    if not os.path.isfile(marker):
        return "none", None, "", None
    try:
        with open(marker, encoding="utf-8-sig") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        # decision B: a marker nobody can read is held -- nothing here names the
        # run's process, its report or its queue, so no second train starts
        # beside it and no end of a run is read from it
        return ("marker_unreadable", None,
                "the train's marker cannot be read: no second train starts "
                "beside it", None)
    problem = _marker_problem(body)
    if problem:
        # decision A #3: valid JSON without the fields a run needs is unreadable
        # too -- kept, and paged, never consumed as an ended run
        return ("marker_unreadable", None,
                "the train's marker cannot be read (%s): no second train starts "
                "beside it" % (problem,), None)
    identity = ifc.ProcessIdentity(int(body.get("pid") or 0),
                                   body.get("created_at"))
    started = float(body.get("started_at") or 0)
    limit = float(body.get("timeout_s") or 0)
    moment = float(now if now is not None else time.time())
    running = bool(alive(identity))
    timed_out = bool(body.get("timed_out")) or bool(
        running and limit and moment - started > limit)
    if timed_out and running and kill is not None:
        kill(identity)
        running = bool(alive(identity))
    peek = _stderr_peek(str(body.get("stderr") or ""))
    if timed_out:
        body["timed_out"] = True
        # a run past its limit says whether it has ended, so the caller knows
        # whether its marker is still another run's to hold
        body["ended"] = not running
        _write_json(marker, body)
        if running:
            return ("timeout", None,
                    "the train ran past %ss and is still running: no second "
                    "train starts beside it" % int(limit), None)
        return ("timeout", None,
                "the train ran past %ss and has ended%s"
                % (int(limit), ("; stderr: %s" % peek) if peek else ""), None)
    if running:
        return "running", None, "", None
    code = exit_code if exit_code is not None else body.get("exit_code")
    report_path = str(body.get("report") or "")
    try:
        with open(report_path, encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError:
        text = ""
    report, why = _parsed(int(code or 0), text, peek)
    if code is None:
        # LED-4#3: this governor did not start this run, so it holds no exit
        # code for it, and a batch it landed would never be read. The report is
        # the script's own verdict -- `main` exits non-zero on a refusal and on
        # a batch void or paged, and 0 otherwise -- so the report decides here.
        if report is None:
            return ("unreadable", None,
                    "the train ended, its exit code was not recorded and its "
                    "report does not parse: %s%s"
                    % (why or "no report", ("; stderr: %s" % peek) if peek
                       else ""), None)
        failed = bool(report.get("refused")) or any(
            batch.get("void") or batch.get("pages")
            for batch in report.get("batches") or ())
        return ("failed" if failed else "done", report,
                "the run's exit was not recorded; the report's own verdict",
                1 if failed else 0)
    if report is None:
        return "unreadable", None, why, int(code)
    if int(code) != 0:
        return ("failed", report,
                "the train ended %s%s" % (code, ("; stderr: %s" % peek)
                                          if peek else ""), int(code))
    return "done", report, "", int(code)


def _drop(path):
    try:
        os.remove(path)
    except OSError:
        pass


def over(state_root):
    """Has the run this folder's marker names ended? (`read_script`'s own word.)"""
    try:
        with open(os.path.join(state_root, RUN_NAME),
                  encoding="utf-8-sig") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        return False
    return isinstance(body, dict) and body.get("ended") is True


def run_of(state_root):
    """The run this folder's marker names: its process and the instant it began.

    Decision D: a train's failure is about the **run** — two runs that fail are
    two pages — and this is what names one run across ticks and restarts. It is
    read from the marker, never from the diagnostic text.
    """
    try:
        with open(os.path.join(state_root, RUN_NAME),
                  encoding="utf-8-sig") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        return ""
    if not isinstance(body, dict):
        return ""
    pid, started = body.get("pid"), body.get("started_at")
    if pid is None and started is None:
        return ""
    return "%s@%s" % (pid, started)


def failure_thing(branch, report, state_root):
    """What one ended run's failure is about: the run, or the base it never worked.

    A refusal **before any work** — a lease another process holds — is one
    condition of the base, and it stays one page until it is cured. Every other
    failure is the run's own: two runs that fail are two pages, and the same run
    read again — while it is still running past its limit, and after it ends — is
    the same page. The reading is the run's own report and marker, never the
    sentence that describes the failure, and never the exit code's provenance.
    """
    if isinstance(report, dict) and not (report.get("batches")
                                         or report.get("records")):
        return str(branch)
    run = run_of(state_root)
    return "%s@run:%s" % (branch, run) if run else str(branch)


def forget(state_root):
    """The run's marker: removed only once the governor has saved what it read."""
    _drop(os.path.join(state_root, RUN_NAME))


RECORDS_NAME = "records"


def remote_identity(remote):
    """The one spelling a repository is named by in a digest.

    Surrounding space, a trailing slash, one `.git` ending and letter case are
    not the repository. A real train landed a batch, and git read the identical
    base head through each of those spellings while three of the four selected
    another record folder and a restarted tick attributed nothing (the outside
    reader's defect 3).
    """
    text = str(remote or "").strip()
    while text.endswith("/"):
        text = text[:-1]
    if text.lower().endswith(".git"):
        text = text[:-4]
    return text.strip().lower()


def records_home(body):
    """The digest a train's records are filed under: its repository and its base.

    `core/merge_train.main` keeps its records in a folder, and one work folder
    held every run's: a record of another repository that happens to use the same
    branch name, or of another base, was read as this bar's landing -- and a
    record of another base that a kill left half-written held this one. The
    remote is read in its one spelling (`remote_identity`): a repository named
    four ways is one folder, one digest, and one set of remembered facts.
    """
    digest = hashlib.sha256(("%s|%s" % (
        remote_identity((body or {}).get("remote")),
        str((body or {}).get("branch") or "").strip())).encode("utf-8"))
    return digest.hexdigest()[:12]


def records_of(body):
    """The folder one repository's and one base's records live in.

    The shipped command is given this folder (`--records`), and the reader reads
    this same function's answer, so the writer and the reader cannot disagree
    about where a record is.
    """
    work = str((body or {}).get("work") or "").strip()
    return os.path.join(work, RECORDS_NAME, records_home(body)) if work else ""


def _landed_record(record):
    """Is this record the train's own word that its batch stands on the base?"""
    if record.get("state") != "landed" or record.get("landed") is not True:
        return False
    if record.get("void") or record.get("dry_run"):
        return False
    readback = record.get("readback")
    return isinstance(readback, dict) and readback.get("on_base") is True


def own(body, branch):
    """`(landed, waiting, why)`: what this base's own records say.

    `landed` is every member a record of this base says stands on it
    (`_landed_record`). `waiting` is every member of a record the train has **not
    settled** -- the merge happened and its read-back did not, or the run died
    before the merge was decided. Those members are the train's own: the tick
    names them as waiting for the train's read-back and never pages them as an
    outside merge, and the next train's own reconcile settles them as it does
    today. `why` is set when the records cannot be read at all.
    """
    import merge_train as merge_train_module
    folder = records_of(body)
    if not folder or not os.path.isdir(folder):
        return set(), set(), None
    try:
        # decision A #3: a folder that cannot be listed is not an empty one.
        # `Path.glob` swallows the refusal and answers nothing, so the listing is
        # asked for here: an unreadable folder is held and paged like a record
        # that cannot be read, and nothing is claimed about what the train did
        os.listdir(folder)
        store = merge_train_module.RecordStore(folder)
        records = store.all_records()
        pending = store.pending()
    except (merge_train_module.TrainRefused, OSError) as exc:
        return None, None, "the train's batch records cannot be read (%s)" % (exc,)
    landed, waiting = set(), set()
    for record in records:
        if str(record.get("base_ref") or "") != str(branch or ""):
            continue
        if _landed_record(record):
            landed |= _numbers_of(record)
    for record in pending:
        if str(record.get("base_ref") or "") != str(branch or ""):
            continue
        waiting |= _numbers_of(record)
    return landed, waiting, None


def _numbers_of(record):
    """The PR numbers one record's batch names."""
    out = set()
    for one in _batch_numbers(record):
        try:
            out.add(int(one))
        except (TypeError, ValueError):
            continue
    return out


def landed(body, branch):
    """`(numbers, why)`: the members the train's own records say landed.

    The printed report is not the evidence of a landing: a dry run prints one
    and lands nothing, a run that dies prints none and may have landed a batch,
    and a report found beside a run may be an earlier run's. The train writes
    one durable record per batch -- begun before its merge, completed after its
    own read-back -- and a record says `landed` only once the tested commit was
    read back on the base: `state`, `landed`, no `void` and no dry run, and
    `readback.on_base` true. A member is landed when a record of this base says
    so; `why` is set when the records cannot be read at all, and then nothing is
    claimed.
    """
    numbers, _waiting, why = own(body, branch)
    return numbers, why


def _write_json(path, body):
    aside = path + ".tmp"
    with open(aside, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(body, sort_keys=True))
    os.replace(aside, path)
