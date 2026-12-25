#!/usr/bin/env python3
"""The workflow's own calls: the four-output producer, where it must be (W1).

The sprint A/B's four replay outputs are written by one command of the candidate
tree, and an arm's report is hashed over them. So the command has to be there
*before* the join reads the folder, and its exit has to stop the job: a folder
of an older run, or of no run, is a mix the compare cannot see.

These tests read `.github/workflows/*.yml` as text. The repository has no YAML
parser and none is added (core/rule_register.py's reader is the one exception,
for its own keyed rules), so the reader here is deliberately small: job keys at
two spaces, steps at six, a step's body until the next step.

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
SPRINT_MANIFEST = "scripts/check_sprint_manifest.py"
AB_SPEC = "packages/arguspilot/ab_spec.py"
GATE = "packages/arguspilot/ab_verdict.py gate"

#: Arm A is one push and two runs: one workflow file each (W4).
ARM_A = (("ab-arm-a.yml", "reference"), ("ab-arm-a-repeat.yml", "repeat"))


def read(path):
    """{job: [(name, body_lines)]} for one workflow file, from its text alone."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    jobs, job, step, seen_jobs = {}, None, None, False
    for line in lines:
        if re.match(r"^jobs:\s*$", line):
            seen_jobs = True
            continue
        if re.match(r"^[A-Za-z0-9_\"'-]", line) and not line.startswith(" "):
            seen_jobs = False if not re.match(r"^jobs:", line) else seen_jobs
            job = step = None
            continue
        if not seen_jobs:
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
    return {name: [(title, body) for title, body in steps] for name, steps in jobs.items()}


def name_of(body_lines, current):
    """A step's name, from the `name:` line of its body when it is not inline."""
    if current:
        return current
    for line in body_lines:
        found = re.match(r"^\s+name:\s*(.*)$", line)
        if found:
            return found.group(1).strip().strip("\"'")
    return ""


def step(workflow, job, title):
    """(name, body_lines) of the step named `title` in `job`."""
    jobs = read(WORKFLOWS / workflow)
    if job not in jobs:
        raise AssertionError("%s has no job %r; it has %s"
                             % (workflow, job, sorted(jobs)))
    for name, body in jobs[job]:
        if name_of(body, name) == title:
            return name, body
    raise AssertionError("%s/%s has no step %r; it has %s"
                         % (workflow, job, title,
                            [name_of(body, name) for name, body in jobs[job]]))


def line_of(body, needle):
    """The index of the first line holding `needle`, or -1."""
    for index, line in enumerate(body):
        if needle in line:
            return index
    return -1


class ProducerBeforeJoin(unittest.TestCase):
    """W1: the producer is called, before the join, and its exit stops the job."""

    def check(self, workflow, job, title, base_corpus=False):
        _name, body = step(workflow, job, title)
        text = "\n".join(body)
        produced = line_of(body, PRODUCER)
        joined = line_of(body, JOIN)
        self.assertGreaterEqual(produced, 0,
                                "%s/%s does not call the four-output producer"
                                % (workflow, job))
        self.assertGreaterEqual(joined, 0,
                                "%s/%s does not join a report" % (workflow, job))
        self.assertLess(produced, joined,
                        "%s/%s calls the producer after the join: the join hashes "
                        "a folder the producer has not written" % (workflow, job))
        self.assertNotIn("continue-on-error", text,
                         "%s/%s may not let a failure pass" % (workflow, job))
        self.assertNotIn("|| true", text,
                         "%s/%s may not swallow the producer's exit" % (workflow, job))
        following = "\n".join(body[produced:produced + 3])
        self.assertRegex(following, r"if \(\$LASTEXITCODE -ne 0\) \{ exit 1 \}",
                         "%s/%s runs the producer with no exit guard after it"
                         % (workflow, job))
        if base_corpus:
            before = "\n".join(body[max(0, produced - 2):produced + 3])
            self.assertIn("$env:AB_BASE_DIR", before,
                          "%s/%s does not choose the corpus by the base tree"
                          % (workflow, job))

    def test_ci_joins_arm_b_over_the_four_outputs(self):
        self.check("ci.yml", "suites",
                   "One report for arm B, when this tree carries the sprint's manifest")

    def test_each_arm_a_run_joins_over_the_four_outputs(self):
        for workflow, job in ARM_A:
            self.check(workflow, job, "One report for this arm", base_corpus=True)


class TwoRunsFromOnePush(unittest.TestCase):
    """W4: the repeat is its own run, so the compare's three runs are three runs.

    Sprint 1's compare said NOT_MEASURED `repeat_is_reference`: one push started
    one workflow file, and its two jobs wrote one `run_id` and one attempt, so
    the repeat was the reference under another name. The host makes one run per
    workflow file per push, so the arm is two files -- one push, two runs, two
    run ids, no button and no wider permission.
    """

    def test_one_push_starts_two_runs_and_neither_is_the_other(self):
        names, jobs = [], []
        for workflow, job in ARM_A:
            text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
            self.assertIn('branches: ["ab/arm-a/**"]', text,
                          "%s does not start on an ab/arm-a push" % workflow)
            self.assertIn("contents: read", text,
                          "%s asks for more than read" % workflow)
            title = [line for line in text.splitlines() if line.startswith("name:")]
            self.assertTrue(title, "%s has no workflow name" % workflow)
            names.append(title[0])
            found = read(WORKFLOWS / workflow)
            self.assertEqual(len(found), 1,
                             "%s holds %s jobs: one run is one file, one job"
                             % (workflow, sorted(found)))
            jobs.append(job)
            self.assertIn(job, found)
        self.assertEqual(len(set(names)), 2, "the two runs are one workflow: %s" % names)
        self.assertEqual(len(set(jobs)), 2, jobs)

    def test_the_two_reports_name_their_own_host_run(self):
        for workflow, job in ARM_A:
            _name, body = step(workflow, job, "One report for this arm")
            text = "\n".join(body)
            self.assertIn("--run-id ${{ github.run_id }}", text,
                          "%s does not name the host's own run" % workflow)
            self.assertIn("--attempt ${{ github.run_attempt }}", text,
                          "%s does not name the host's own attempt" % workflow)


class SprintGateBeforeB(unittest.TestCase):
    """W3: the sprint's manifest, spec and gate are judged before the B run starts."""

    STEP = "A/B gate: the sprint's pre-registration, before the B run starts (AB-1)"

    def steps(self):
        return read(WORKFLOWS / "ci.yml")["suites"]

    def titles(self):
        return [name_of(body, name) for name, body in self.steps()]

    def body(self, title):
        for name, lines in self.steps():
            if name_of(lines, name) == title:
                return lines
        raise AssertionError("ci.yml has no step %r; it has %s" % (title, self.titles()))

    def test_the_gate_is_judged_before_the_b_run_starts(self):
        titles = self.titles()
        self.assertIn(self.STEP, titles,
                      "ci.yml has no pre-B gate step; it has %s" % titles)
        self.assertLess(titles.index(self.STEP), titles.index("Suite matrix"),
                        "the gate runs after the B run has been spent")
        joined = [one for one in titles if one.startswith("One report for arm B")]
        self.assertTrue(joined, titles)
        self.assertLess(titles.index(self.STEP), titles.index(joined[0]),
                        "the gate runs after the arm B join")

    def test_each_call_stops_the_job_and_none_is_swallowed(self):
        body = self.body(self.STEP)
        text = "\n".join(body)
        self.assertNotIn("continue-on-error", text)
        self.assertNotIn("|| true", text)
        for needle, guard in (
                (SPRINT_MANIFEST, r"if \(\$LASTEXITCODE -ne 0\) \{ .*exit 1 \}"),
                (AB_SPEC, r"if \(\$LASTEXITCODE -ne 0\) \{ .*exit 1 \}"),
                (GATE, r"if \(\$LASTEXITCODE -ne 0\) \{ .*exit \$LASTEXITCODE \}")):
            with self.subTest(call=needle):
                at = line_of(body, needle)
                self.assertGreaterEqual(at, 0, "the step never calls %s" % needle)
                self.assertNotIn("|| true", body[at])
                following = "\n".join(body[at:at + 3])
                self.assertRegex(following, guard,
                                 "%s is called without its exit stopping the job"
                                 % needle)
        self.assertIn("--stage before_b", text)
        self.assertIn("--brief-out", text)

    def test_the_brief_is_kept_even_when_the_gate_stops(self):
        steps = self.steps()
        titles = [name_of(body, name) for name, body in steps]
        after = titles[titles.index(self.STEP):]
        kept = [(name_of(body, name), body) for name, body in steps
                if "ab-gate/" in "\n".join(body) and "upload-artifact" in "\n".join(body)]
        self.assertTrue(kept, "no step keeps the gate's brief: %s" % titles)
        name, body = kept[0]
        self.assertIn(name, after, "the brief is kept before the gate writes it")
        self.assertIn("if: always()", "\n".join(body),
                      "the brief is kept only on success")

    def test_the_pointer_names_a_sprint_whose_manifest_exists(self):
        pointer = json.loads((ROOT / POINTER).read_text(encoding="utf-8"))
        sprint = pointer.get("sprint")
        self.assertTrue(sprint, pointer)
        self.assertTrue((ROOT / "evals" / "ab" / sprint / "manifest.json").is_file(),
                        "evals/ab/%s/manifest.json is not there" % sprint)


if __name__ == "__main__":
    unittest.main()
