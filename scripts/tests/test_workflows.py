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

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

PRODUCER = "packages/arguspilot/replay_outputs.py produce"
JOIN = "scripts/run_report.py join"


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

    def test_both_jobs_of_arm_a_join_over_the_four_outputs(self):
        for job in ("reference", "repeat"):
            self.check("ab-arm-a.yml", job, "One report for this arm",
                       base_corpus=True)


if __name__ == "__main__":
    unittest.main()
