#!/usr/bin/env python3
"""The workflow's own calls: where they must be, and what must not disarm them.

Three rules live in `.github/workflows` and nowhere else:

  * **W1** the four replay outputs are produced before every join, in the arm-B
    step of ci.yml and in each arm-A run, and a failing producer fails the job;
  * **W3** ci.yml judges the sprint's pre-registration (its manifest, its spec
    and, when there is one, its collected record) before the B run starts, and
    each of the gate's exits 1, 2 and 3 stops the job;
  * **W4** arm A is two workflow files, so one push starts two runs and the
    repeat is not the reference under another name.

These tests read the files as text. The repository has no YAML parser and none
is added (`core/rule_register.py` has its own strict reader for the rules it
keys), so the reader here is deliberately small: job keys at two spaces, steps
at six, a step's body until the next step. `GuardIsLoadBearing` then runs the
same checks over weakened copies -- a call removed, moved behind the join, a
`continue-on-error`, a `|| true` -- and each one must be caught, so the guard is
proved every time it runs rather than once in a log.

Run: python -m unittest discover -s scripts/tests -v
"""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

PRODUCER = "packages/arguspilot/replay_outputs.py produce"
JOIN = "scripts/run_report.py join"
POINTER = "evals/ab/current.json"
SPRINT_MANIFEST = "scripts/check_sprint_manifest.py check"
AB_SPEC = "packages/arguspilot/ab_spec.py"
GATE = "packages/arguspilot/ab_verdict.py gate"
RECORD = "scripts/check_sprint_manifest.py record"
#: The line ci.yml must print when the gate has no record to read (Q1b).
NO_RECORD = "the A/B gate was NOT applied: no record yet"

#: Arm A is one push and two runs: one workflow file each (W4).
ARM_A = (("ab-arm-a.yml", "reference"), ("ab-arm-a-repeat.yml", "repeat"))
GATE_STEP = "A/B gate: the sprint's pre-registration, before the B run starts (AB-1)"
ARM_B_STEP = "One report for arm B, when this tree carries the sprint's manifest"
DONE_STEP = "Keep the A/B gate's brief, also when it stops the job"


# ---------------------------------------------------------------------------
# the reader: jobs of a workflow file, and the steps inside them


def jobs_of(text):
    """{job: [(name, body_lines)]} from a workflow's text."""
    jobs, job, step, seen = {}, None, None, False
    for line in text.splitlines():
        if re.match(r"^jobs:\s*$", line):
            seen = True
            continue
        if line[:1] not in (" ", "", "#") and not re.match(r"^jobs:", line):
            seen, job, step = False, None, None
            continue
        if not seen:
            continue
        found = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
        if found:
            job = found.group(1)
            jobs.setdefault(job, [])
            step = None
            continue
        if re.match(r"^      - ", line) and job is not None:
            step = ["", []]
            jobs[job].append(step)
            rest = line[8:]
            inline = re.match(r"^name:\s*(.*)$", rest)
            if inline:
                step[0] = inline.group(1).strip().strip("\"'")
            else:
                uses = re.match(r"^uses:\s*(\S+)", rest)
                if uses:
                    step[0] = "uses: %s" % uses.group(1)
            continue
        if step is not None:
            step[1].append(line)
    return {name: [(name_of(body, title), body) for title, body in steps]
            for name, steps in jobs.items()}


def name_of(body_lines, current):
    """A step's name, from the `name:` line of its body when it is not inline."""
    if current:
        return current
    for line in body_lines:
        found = re.match(r"^\s+name:\s*(.*)$", line)
        if found:
            return found.group(1).strip().strip("\"'")
    return ""


def read(path):
    return jobs_of(Path(path).read_text(encoding="utf-8"))


def titles(jobs, job):
    return [name for name, _body in jobs.get(job) or []]


def step_in(jobs, workflow, job, title):
    """The body of the step named `title`; a missing job or step is one message."""
    if job not in jobs:
        raise AssertionError("%s has no job %r; it has %s"
                             % (workflow, job, sorted(jobs)))
    for name, body in jobs[job]:
        if name == title:
            return body
    raise AssertionError("%s/%s has no step %r; it has %s"
                         % (workflow, job, title, titles(jobs, job)))


def line_of(body, needle):
    for index, line in enumerate(body):
        if needle in line:
            return index
    return -1


# ---------------------------------------------------------------------------
# the checks, as functions, so a weakened copy can be held to them too


def producer_problems(jobs, workflow, job, title, base_corpus=False):
    """What W1 finds missing in one arm's join step; [] when it is whole."""
    body = step_in(jobs, workflow, job, title)
    text = "\n".join(body)
    produced, joined = line_of(body, PRODUCER), line_of(body, JOIN)
    problems = []
    if produced < 0:
        problems.append("%s/%s does not call the four-output producer"
                        % (workflow, job))
        return problems
    if joined < 0:
        problems.append("%s/%s does not join a report" % (workflow, job))
        return problems
    if "continue-on-error" in text:
        problems.append("%s/%s may not let a failure pass" % (workflow, job))
    if "|| true" in text:
        problems.append("%s/%s may not swallow the producer's exit"
                        % (workflow, job))
    if produced > joined:
        problems.append("%s/%s calls the producer after the join: the join hashes "
                        "a folder the producer has not written" % (workflow, job))
    following = "\n".join(body[produced:produced + 3])
    if not re.search(r"if \(\$LASTEXITCODE -ne 0\) \{ exit 1 \}", following):
        problems.append("%s/%s runs the producer with no exit guard after it"
                        % (workflow, job))
    if base_corpus:
        before = "\n".join(body[max(0, produced - 2):produced + 3])
        if "$env:AB_BASE_DIR" not in before:
            problems.append("%s/%s does not choose the corpus by the base tree"
                            % (workflow, job))
    return problems


def gate_problems(jobs):
    """What W3 finds missing before the B run; [] when the step is whole."""
    problems = []
    if "suites" not in jobs:
        return ["ci.yml has no suites job"]
    names = titles(jobs, "suites")
    for wanted in (GATE_STEP, "Suite matrix", ARM_B_STEP, DONE_STEP):
        if wanted not in names:
            problems.append("ci.yml/suites has no step %r; it has %s"
                            % (wanted, names))
    if problems:
        return problems
    if not names.index(GATE_STEP) < names.index("Suite matrix"):
        problems.append("the gate runs after the B run has been spent")
    if not names.index(GATE_STEP) < names.index(ARM_B_STEP):
        problems.append("the gate runs after the arm B join")
    body = step_in(jobs, "ci.yml", "suites", GATE_STEP)
    text = "\n".join(body)
    if "continue-on-error" in text:
        problems.append("the gate step may not let a failure pass")
    if "|| true" in text:
        problems.append("the gate step may not swallow an exit")
    for needle, guard in (
            (SPRINT_MANIFEST, r"if \(\$LASTEXITCODE -ne 0\) \{ .*exit 1 \}"),
            (AB_SPEC, r"if \(\$LASTEXITCODE -ne 0\) \{ .*exit 1 \}"),
            (RECORD, r"if \(\$LASTEXITCODE -ne 0\) \{ .*exit 1 \}"),
            (GATE, r"if \(\$LASTEXITCODE -ne 0\) \{ .*exit \$LASTEXITCODE \}")):
        at = line_of(body, needle)
        if at < 0:
            problems.append("the gate step never calls %s" % needle)
            continue
        if "|| true" in body[at]:
            problems.append("%s is called behind `|| true`" % needle)
        if not re.search(guard, "\n".join(body[at:at + 3])):
            problems.append("%s is called without its exit stopping the job"
                            % needle)
    if "--stage before_b" not in text:
        problems.append("the spec is not asked at --stage before_b")
    if "--brief-out" not in text:
        problems.append("the gate's brief is not written")
    if NO_RECORD not in text:
        problems.append("the step does not say in plain words that the gate was "
                        "not applied: %r" % NO_RECORD)
    kept = [(name, body) for name, body in jobs["suites"]
            if "ab-gate/" in "\n".join(body) and "upload-artifact" in "\n".join(body)]
    if not kept:
        problems.append("no step keeps the gate's brief")
    else:
        name, keep = kept[0]
        if names.index(name) < names.index(GATE_STEP):
            problems.append("the brief is kept before the gate writes it")
        if "if: always()" not in "\n".join(keep):
            problems.append("the brief is kept only on success")
    return problems


def two_run_problems(files):
    """W4: two files, one job each, one push, two names, read-only."""
    problems, names, jobs_ids = [], [], []
    for workflow, job in files:
        path = WORKFLOWS / workflow
        if not path.is_file():
            problems.append("%s is not there" % workflow)
            continue
        text = path.read_text(encoding="utf-8")
        if 'branches: ["ab/arm-a/**"]' not in text:
            problems.append("%s does not start on an ab/arm-a push" % workflow)
        if "contents: read" not in text:
            problems.append("%s asks for more than read" % workflow)
        title = [line for line in text.splitlines() if line.startswith("name:")]
        if not title:
            problems.append("%s has no workflow name" % workflow)
        else:
            names.append(title[0])
        found = read(path)
        if len(found) != 1:
            problems.append("%s holds %s jobs: one run is one file, one job"
                            % (workflow, sorted(found)))
        if job not in found:
            problems.append("%s has no job %r" % (workflow, job))
        else:
            jobs_ids.append(job)
    if len(set(names)) != 2:
        problems.append("the two runs share one workflow name: %s" % names)
    if len(set(jobs_ids)) != 2:
        problems.append("the two runs share one job id: %s" % jobs_ids)
    return problems


# ---------------------------------------------------------------------------
# W1: the producer


class ProducerBeforeJoin(unittest.TestCase):
    """W1: the producer is called, before the join, and its exit stops the job."""

    def test_ci_joins_arm_b_over_the_four_outputs(self):
        self.assertEqual(producer_problems(read(WORKFLOWS / "ci.yml"), "ci.yml",
                                           "suites", ARM_B_STEP), [])

    def test_each_arm_a_run_joins_over_the_four_outputs(self):
        for workflow, job in ARM_A:
            with self.subTest(workflow=workflow):
                self.assertEqual(producer_problems(read(WORKFLOWS / workflow),
                                                   workflow, job,
                                                   "One report for this arm",
                                                   base_corpus=True), [])


# ---------------------------------------------------------------------------
# W3: the gate before the B run


class SprintGateBeforeB(unittest.TestCase):
    """W3: the sprint's manifest, spec and record are judged before the B run."""

    def test_the_pre_registration_is_whole_before_the_b_run(self):
        self.assertEqual(gate_problems(read(WORKFLOWS / "ci.yml")), [])

    def test_the_pointer_names_a_sprint_whose_manifest_exists(self):
        pointer = json.loads((ROOT / POINTER).read_text(encoding="utf-8"))
        sprint = pointer.get("sprint")
        self.assertTrue(sprint, pointer)
        self.assertTrue((ROOT / "evals" / "ab" / sprint / "manifest.json").is_file(),
                        "evals/ab/%s/manifest.json is not there" % sprint)


# ---------------------------------------------------------------------------
# W4: two runs from one push


class TwoRunsFromOnePush(unittest.TestCase):
    """W4: the repeat is its own run, so the compare's three runs are three runs."""

    def test_one_push_starts_two_runs(self):
        self.assertEqual(two_run_problems(ARM_A), [])

    def test_the_two_reports_name_their_own_host_run(self):
        for workflow, job in ARM_A:
            with self.subTest(workflow=workflow):
                _name, body = [(name, body) for name, body in
                               read(WORKFLOWS / workflow)[job]
                               if name == "One report for this arm"][0]
                text = "\n".join(body)
                self.assertIn("--run-id ${{ github.run_id }}", text)
                self.assertIn("--attempt ${{ github.run_attempt }}", text)


# ---------------------------------------------------------------------------
# W5: the guard itself, over weakened copies


def _without(line_marker, text, count=1):
    """`text` with the first line holding `line_marker` and its guard removed."""
    lines = text.splitlines()
    at = [index for index, line in enumerate(lines) if line_marker in line][0]
    return "\n".join(lines[:at] + lines[at + count:])


def _after_join(text):
    """The producer's call and guard moved behind the join in the same step."""
    lines = text.splitlines()
    at = [index for index, line in enumerate(lines) if PRODUCER in line][0]
    moved = lines[at:at + 2]
    lines = lines[:at] + lines[at + 2:]
    join = [index for index, line in enumerate(lines) if JOIN in line][0]
    return "\n".join(lines[:join + 1] + moved + lines[join + 1:])


def _step_spans(lines, indent="      "):
    """(start, end) of every step block at `indent`; end is exclusive."""
    starts = [index for index, line in enumerate(lines)
              if line.startswith(indent + "- ")]
    return [(start, starts[number + 1] if number + 1 < len(starts) else len(lines))
            for number, start in enumerate(starts)]


def _move_step_after(text, moved, anchor):
    """One step block moved behind another one's block."""
    lines = text.splitlines()
    spans = _step_spans(lines)
    where = {}
    for start, end in spans:
        name = name_of([line.strip() for line in lines[start:end]], "")
        for line in lines[start:end]:
            found = re.match(r"^      - name:\s*(.*)$", line)
            if found:
                name = found.group(1).strip().strip("\"'")
                break
        where[name] = (start, end)
    start, end = where[moved]
    block = lines[start:end]
    rest = lines[:start] + lines[end:]
    anchor_at = [index for index, line in enumerate(rest)
                 if anchor in line][0]
    # after the anchor step: the next step start, else the next job key
    following = [index for index, line in enumerate(rest)
                 if index > anchor_at and re.match(r"^      - ", line)]
    at = following[0] if following else len(rest)
    return "\n".join(rest[:at] + block + rest[at:])


class GuardIsLoadBearing(unittest.TestCase):
    """W5: every weakening of a W1 or W3 call is caught by the checks above.

    Each case takes the file as it is, weakens one thing, and asks the same
    function the real test asks. A guard that still passes a weakened workflow is
    not a guard, and this fails here rather than on the runner.
    """

    def weakenings(self, text, title):
        yield "removed", _without(PRODUCER, text, 2)
        yield "moved behind the join", _after_join(text)
        yield "continue-on-error", text.replace(
            "      - name: %s\n" % title,
            "      - name: %s\n        continue-on-error: true\n" % title, 1)
        yield "|| true", text.replace(
            PRODUCER, PRODUCER + " || true", 1)

    def test_each_weakening_of_the_producer_is_caught(self):
        cases = [("ci.yml", "suites", ARM_B_STEP, False)]
        cases += [(workflow, job, "One report for this arm", True)
                  for workflow, job in ARM_A]
        for workflow, job, title, base in cases:
            text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
            self.assertEqual(producer_problems(jobs_of(text), workflow, job, title,
                                               base_corpus=base), [],
                             "%s is not whole to begin with" % workflow)
            for why, weakened in self.weakenings(text, title):
                with self.subTest(workflow=workflow, weakening=why):
                    self.assertTrue(
                        producer_problems(jobs_of(weakened), workflow, job, title,
                                          base_corpus=base),
                        "%s with the producer %s still passes the guard"
                        % (workflow, why))

    def test_each_weakening_of_the_gate_is_caught(self):
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertEqual(gate_problems(jobs_of(text)), [])
        weakenings = {
            "the spec call removed": _without(AB_SPEC, text, 2),
            "the gate call removed": _without(GATE, text, 2),
            "the manifest call removed": _without(SPRINT_MANIFEST, text, 2),
            "the record call removed": text.replace(
                "python %s --folder" % RECORD, "Write-Host \"no record\" # ", 1),
            "the plain line about the unapplied gate removed": text.replace(
                NO_RECORD, "no record", 1),
            "the gate step moved behind the join": _move_step_after(
                text, GATE_STEP, ARM_B_STEP),
            "the gate step moved behind the B run": _move_step_after(
                text, GATE_STEP, "Suite matrix"),
            "continue-on-error on the gate step": text.replace(
                "      - name: \"%s\"\n" % GATE_STEP,
                "      - name: \"%s\"\n        continue-on-error: true\n" % GATE_STEP, 1),
            "|| true on the gate call": text.replace(
                GATE, GATE + " || true", 1),
            "the brief kept only on success": text.replace(
                "      - name: %s\n        if: always()\n" % DONE_STEP,
                "      - name: %s\n" % DONE_STEP, 1),
        }
        for why, weakened in weakenings.items():
            with self.subTest(weakening=why):
                self.assertTrue(gate_problems(jobs_of(weakened)),
                                "ci.yml with %s still passes the guard" % why)


if __name__ == "__main__":
    unittest.main()
