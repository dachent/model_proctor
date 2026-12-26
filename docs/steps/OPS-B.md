# OPS-B — the doctor's rows, the owner channel, the per-lane age

Lane OPS-B of sprint 3 (train 7), branched from `origin/step/S2-train6`
(7d61abb). The lead's items: the doctor's `anchor` row and every row that can
never be clean; the incident close as one case of the owner channel (AUT-2); the
per-lane session age (4.10). Readings used: `lanes/s1/judge/a.md` (AUT-2),
`b.md`, `d.md`.

## The packages

| Pkg | Delivers | Files |
|---|---|---|
| P1 | the doctor's rows name the module that writes each of them, and a healthy store reads clean | `packages/arguspilot/views.py`, `packages/arguspilot/tests/test_ops_b_doctor.py`, `packages/arguspilot/tests/test_views.py` |
| P2 | the owner channel: one stage that turns the owner's comment on an item the governor opened into a hold release, a ruling, a grant or an incident close | `packages/arguspilot/gov/owner_channel.py`, `packages/arguspilot/gov/incident_close.py`, `packages/arguspilot/owner_lines.py`, `packages/arguspilot/gov/tick.py` (one import, one stage), `packages/arguspilot/tests/test_ops_b_owner_channel.py`, `packages/arguspilot/tests/test_ops_b_incidents.py` |
| P3 | the per-lane session age on the status, from the ledger | `packages/arguspilot/views.py`, `packages/arguspilot/tests/test_ops_b_doctor.py` |

## The rules the packages carry

- **A doctor row names its writer.** `SOURCES` names the module that writes the
  row (`gov/upkeep.py` for the anchor and the four figures, `core/ledger.py` for
  tickets, `core/backup.py` for the backup); the test fails when a named module is
  missing or does not carry the token that writes the row, and one real store —
  two ticks on the fake family, one turn the host reports usage for, `probes` —
  reads `clean`.
- **A count of events that did not happen is 0.** `governor_restarts` and
  `code_host_429` read `NOT_RECORDED` at zero and so could never be clean on a
  healthy install; they read `OK 0` now, and the views control follows.
- **The owner's comment is one act, and only the owner's.** The author is compared
  with `code.owner`; the wording is `owner_lines`; the act must name the item's own
  subject; the source is the platform form (`jira:comment:1001`); one comment
  serves one item once, and an edit before the act is new content.
- **Nothing unclear is guessed.** A prose comment from the owner is recorded
  `unclear`; act-shaped text from anyone else is recorded `relayed` and approves
  nothing; a tracker with no platform comment form approves nothing.
- **The incident close is one case of it.** `CLOSE <incident id>` calls
  `incident_close.close_one`, the same close the incident tests drive through the
  tick.

## What is not built, named

- A **relay** may start reversible work inside an already ruled scope (AUT-2 R23);
  relays are recorded and approve nothing. The start half is **not built and
  waits**: it is a decision in `gov/dispatch.py`, and `record_relay` refuses a
  relay as an approval by design.
- The channel reads **PR comments** only where the host opened a `pr_open` intent
  the governor can see; no test drives that leg through the tick.
- An ask's answer is bound to the **ask's ticket**, not to one of its listed
  options; the option list is `ask.py`'s and this channel does not read it.
- AUT-2 R20/R21 (the G0 scope manifest as the one exception path) is untouched.

## Readers checked

- `judge/a.md` AUT-2 ("no shipped caller records a ruling or grant") is **true** at
  this base: `record_ruling`/`record_grant` appear only in the register, the
  contract suite and the scene runners, and `gov/bar_hook.py` only reads. P2 is
  that caller.
- `judge/b.md` item 5 ("`docs/steps/E2E-B.md` is absent") is **true for this
  base**: the file exists only on `step/E2E-B`, and train 6 did not carry it.
- `judge/d.md` AUT-8 ("no producer emits a command ask") still holds after P2: the
  channel answers with act lines, never with commands.
