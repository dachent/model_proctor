# S11f-B step plan: the CTL-6 calibration record and the PUB-1a control corpus

Step `S11f` of the harness v3 build (plan 4.3 row S11f; rows CTL-6, PUB-1a). The
step's scripted checks and disproof live in the S11f lane; this branch ships the
two **inputs** that `docs/controls/pending.json` gave to S11f, and nothing else.
Lane: `>> s1/S11f-B`, cut from `origin/step/S2-train6`.

## What the two rows asked for, and what is now shipped

| Pending id | Refusal it names | What now exists | The shipped path |
|---|---|---|---|
| `pub-1a-count-corpus-missing` | `count_corpus_unfit` | `docs/controls/count-corpus` (8 rows: a duplicate, a contrary, an unclassifiable and two plain rows, with the answer in `expected.json`), `scripts/count_rows.py` | `packages/arguspilot/counts.py --corpus … --script …`, and `publish_gate.decide` → `counts.check_record` before a permission is written |
| `ctl-6-calibration-input-missing` | `records_none` | `docs/controls/calibration.json` and the corpus it is measured on, `docs/controls/calibration-corpus` | `core/gate_calibration.py --record …`, and `core/control_registry.py --check`, which reads the shipped record and refuses an uncalibrated blocking gate |

Both are **live** controls now (registry files
`packages__arguspilot__counts.json` and `core__control_registry.json`); the two
pending rows are gone. The registry has no rule for a pending id whose refusal
already has a live row, so both ids are live over one refusal each, with their
own seed through their own shipped CLI, as the lead's rule allows.

## PUB-1a

`publish.count` in the pipeline config (a repo-relative corpus path) makes a typed
count a condition of publishing: the run must carry a `bvh.counts.record/1`
measured on *that* corpus, and `counts.check_record` re-runs the record's script
on the corpus and on the project's own rows. A record measured on another corpus,
or one whose totals the script does not reproduce, is `publish_count_unchecked`.
A config that names no corpus publishes no count. `counts.registration` still
registers a script (its own row schema), and the record is the project's typed
count, never the corpus's own answer.

## CTL-6

`docs/controls/calibration-corpus/cases.json` holds five made-up artifacts, each
with the platform's verdict and the local verdict the shipped check must give,
fixed before the run. `scripts/build_calibration.py` executes the shipped check,
refuses `calibration_input_drift` when the measured verdict differs from the
fixed one, and writes the record atomically.

| Gate | Blocking | Gate file | Samples | State |
|---|---|---|---|---|
| `outbound-scan` | yes | `core/scan_engine.py` | 2 accepted, 3 rejected, all agreeing | calibrated |
| `council-review` | no (advisory) | `packages/arguspilot/council.py` | none | blocking nothing; the reason is in the record |

The platform column is a **recorded answer** (this repository makes no live call);
its `source` says so per sample. The live re-measurement, to be run once a route
exists, is exactly:

    python packages/arguspilot/council.py run --draft <draft.md> --ticket <KEY> \
      --plan-id <id> --tier T2 --db <ledger> --round 1 --work <folder> \
      --config <config.json>

and the scanner's live leg is one outbound write per corpus case through
`core/outbound_gate.py` with the project's `data_policy`; neither is simulated
here and neither is claimed as done. The gate digest is
`gate_calibration._gate_digest`, which folds CRLF to LF so a checkout's line
endings do not void the record. **Any change to a gate file in the record voids
it**: re-run `python scripts/build_calibration.py` in the same change.

`core/control_registry.py --check` now reads the record: an empty, unreadable or
uncalibrated record is a problem with `gate_calibration`'s own code, and a record
deleted from a tree whose base carried it is `records_none`. A tree that ships no
record, and had none at its base, is silent (a repository with no calibration
ships no gate this check could calibrate).

## What stays UNKNOWN

- The live platform verdict for every calibration sample (recorded, never called).
- The reviewer's live calibration (advisory until a model route runs it).
- Whether a project's real count script matches the corpus: registration is the
  project's act, and the corpus only proves a script that agrees with it.

## Tests and controls

`packages/arguspilot/tests/test_s11f_b.py` (17 cases: the corpus and its
refusals, the publish-gate count wire, the record as the builder measures it, the
advisory reason, an uncalibrated record, and the registry check over an empty, an
uncalibrated and a calibrated record). Controls by id:
`python core/seed_runner.py --only pub-1a-count-corpus-missing` and
`--only ctl-6-calibration-input-missing`, both live.
