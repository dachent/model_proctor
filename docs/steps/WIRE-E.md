# WIRE-E — page-settle, stop, the anchor, the five figures

The rows this step wires: GOV-4 (plan 138, stop), LED-1 R21/R22 (plan 130, the
anchor), GOV-5 R18 (plan 140, usage as reported), LED-4 (the remote write's
reconcile) and OPS-1 (plan 194, `doctor`'s figures and 4.10's five).

## 1. page-settle — the dead holder's lease is the bound

**Finding.** A page whose write landed and whose reply was never read leaves its
intent `WRITTEN` and the killed process's one remote-write lease live for its
60 s (STO-2). `RemoteWriter.holding` refuses every other writer until that lease
ends, so no tick inside the window can settle the row — correctly, and the rule
is not loosened. Two things were wrong around it:

- `gov/wiring.py`'s `settle_writes` mapped the writer's `WriteOutcome` by three
  names it does not have (`ok`, `state`, `detail`; the fields are `intent`,
  `result`, `sent`, `why`), so every settle entry in the tick body read
  `ok: false, state: null, detail: ""` and the record could not say that the
  lease was the reason. It now names the row's state, whether the sweep sent
  anything, the result and the writer's own words.
- the mission's `page-settle` state bounded the settle by four immediate ticks
  (about seven seconds), which the lease cannot allow. It now runs four honest
  ticks that must each *name* the lease, then moves the governor's clock past the
  lease's own `ends_at` (the smoke's `late_clock`, on that one process only) and
  requires the row settled within two ticks, with no second write and no second
  comment. The state takes the page a state before it left open (K1's) or makes
  one the same way, so it proves the same thing alone and in the order.

**Red before.** `test_gov_settle.PageSettle` × 2 (`S7b`-style twos: a live
lease named in the tick; the row settled in one tick once the lease has ended)
and the mission's state (`page_intent_not_settled`, four ticks, intent
`WRITTEN`).

## 2. stop — the operator's cancel and a hold that ends a lane

**Finding.** `gov/stop.py` (GOV-4's abort-then-cancel-then-read-back) had no
caller: the spool answered an operator's `cancel` with `request_invalid`
("'cancel' is not one of ('init','reconcile','next') or of this governor's
handlers []"), and a hold on the action `stop` stopped nothing.

**The wiring.** `gov/upkeep.py` (new) holds the calls:

- `upkeep.cancel(governor, …)` is the spool's `cancel` handler: it names the
  lane or sprint (`scope`) or the ticket's lane, builds the tree from
  `control.db` (children included), and ends it in `stop.stop` — abort each
  queued prompt by id, then cancel children first, then read back. The spool's
  answer says what was proven (`proven.quiet`, the per-session read-back, the
  aborted ids) and what was not (`failures`).
- `upkeep.stop_held` is the hold: a hold whose scope is the action `stop`
  (AUT-1's register gates actions as well as lanes) ends every lane with a live
  session, in the same call, and the tick's `hold.stop` names the results.
- A stop that is not quiet pages once (`stop_unproven`), and the page's key
  carries the scope and the first failure, so the same unproven stop is one
  page and a different one is a new page.
- `stop.stop` hands its report to its refusal (`refusal.report`), so a caller
  keeps the evidence instead of only the sentence.

**What cannot be proven here, and is said so.** A session lease records the
governor's own process (`dispatch._bind_run`), not the host's turn processes, and
this build records no per-turn process: the read-back proves the host's own
answer (activity idle, no queued prompt, no active prompt), and the answer says
`processes_recorded: []` with the reason. A stop's deadline is two seconds — a
tick does not block its loop on one.

**Red before.** `test_gov_upkeep.py`: `Cancel` (the proven cancel, and a cancel
that names nothing refused), `Unproven` (a host that answers the cancel and does
not honour it: `not_proven`, one page, no second page) and `Held` (a `stop`
hold) — 4 failures on the base, the spool's own words above.

## 3. the anchor — the chain head, once a day

**Finding.** `core/anchor.py` (LED-1 R21/R22: read the last posted head back,
recompute the chain, withhold on a mismatch and page) had no caller; `grep
anchor` over `gov/` found nothing.

**The wiring.** `upkeep.anchor` is the tick's daily step: with `anchor_issue` and
`anchor_author` in the configuration it calls `anchor.post` when
`anchor_due` says so (24 hours from the newest anchor row), takes the anchor's
own one-tick lease through `governor.leases()`, and answers what it did. A
withheld anchor opens one incident (`anchor:<issue>:<anchor id>`, filed under
the lane `anchor` so the gate that an incident blocks is not the lane that
writes the page), and the tick's own incident step pages it once — the page goes
by the incident's id, so a second tick says nothing more. The two keys are in
`CONFIG_OPTIONAL` and read by `upkeep`, and the join's J4 test now reads
`upkeep.py` too.

**Red before.** `test_gov_upkeep.py::Anchor` × 2: the head is posted on the
first tick and not again the same day, and the next day's tick posts the second;
a tracker that states a head the store does not compute (a rewritten prefix)
makes the next post withhold, posts no comment and opens one incident, and the
next ticks page it exactly once.

## 4. usage and the five figures `doctor` reads

**Finding.** `views.SOURCES` names five figures with no writer —
`tracker_read` (`core/readiness.py`), `restriction_read`
(`core/settings_preflight.py`), `governor_restarts` (`gov/tick.py`),
`code_host_429` (`gov/retry.py`) and `usage` (`core/usage_log.py`) — so `doctor`
read NOT_RECORDED for each, and `core/usage_log.py` had no caller at all.

**The wiring.** `upkeep.figures` is the tick's one step:

- `tracker_read` and `restriction_read`: one event each, when this tick took
  that read (the board, and the settings verdict when the interval was due);
  the state service publishes the newest of each as `tracker_read_at` /
  `restriction_read_at`, which is where `views` reads them.
- `governor_restart`: one event per governor process, with `restart` true when a
  previous tick's instance differs; the instance is the process's own pid and
  creation time (4.3a), and the tick record now carries it.
- `code_host_429`: one event per turn this tick saw fail with the provider's
  `rate_limited` class (the only 429s this build can see; the payload says so).
- `usage`: one row per lane's finished turn — the host's numbers when it reports
  them (`usage_log.record`), and an UNKNOWN row that says why when it does not
  (`record_missing`), never a zero (GOV-5 R18). The host API in this build
  reports no usage at all, so every row is UNKNOWN and `doctor` says
  NOT_RECORDED: that is the truth, and the writer exists.

**Red before.** `test_gov_upkeep.py::Figures` × 4: the two reads and the
restart are written (and an unchanged instance is not a second restart), a turn
the host reported nothing for is stored UNKNOWN with no numbers, a reported row
is stored as reported, and a rate-limited turn is counted once (3 errors and 1
failure on the base; the "reported" case exercises `usage_log` directly and is
the guard for the branch the fixture host cannot produce).

## 5. The lead's four corrections (round 2)

**C1 — `code_host_429` counts the code host's own replies (Q6 was wrong).** A
provider's 429 is not a code-host 429: the writer is now `adapters._observe`,
the wrapper every code-host reply passes through, which counts a status 429 with
the wait the platform stated (its body's field — `session_host.Answer` carries no
headers — and the source is recorded, never a zero). The tick drains the count
(`adapters.take_rate_limits`) and writes one event per reply; a provider failure
is not counted, and the twin asserts exactly that.

**C2 — `governor_restarts` counts restarts.** The first start a store sees is
`governor_start`; only a different instance than the last tick's writes
`governor_restart`, with the previous instance in the payload.

**C3 — a stop is a state, not a moment.** GOV-4's read-back is a loop, so the
tick never waits: a cancel (or a hold on `stop`) opens a `stop` row in the
ledger and takes **one step** — abort the queue, then cancel, then the tree —
and every following tick reads back and takes the next. Quiet closes the row
with the proof; the pass after the last step gives it up and **one** page
(`stop_unproven`). A closed row is not reopened for the same episode (a hold's
id, an operator's request id), so a stop that stands is not redone every tick;
a governor killed between two passes finds the row and carries on. The spool's
answer is written once (the service's own rule): it names the pass and the
row, and the row's last event is the proof.

**C4 — an unconfigured anchor is visible.** Every tick writes one
`anchor_state` event (`configured` / `not_configured` with the reason), the
snapshot carries it, and `status`/`doctor` render a row for it in the new
`NOT_CONFIGURED` state — a governor that posts no chain head is not clean. The
installer's `SETTINGS` list takes `anchor_issue` and `anchor_author`.

## 6. Round 3: the small three, and the turn end taken over from WIRE-A

**(a) The anchor's setting is a fact, not a tick's news.** One `anchor_state`
event per change; `doctor` reads the newest. A daily fact read at 1440 ticks a day
is 1439 rows that say the same thing.

**(b) One stop pass per tick and scope.** A pass is stamped with the tick's own
instant: the second caller in that tick (the tick's sweep or a hold's call) is
told `advanced this tick` and takes none, and a pass closer to the last than
GOV-4's wait (2 s) is told `closer than GOV-4's wait`. What a pass is in seconds:
one per governor tick — 30 s at the shipped interval — so an ordinary stop takes
the abort at once, the cancel on the next tick and the tree after; a tick asked
to run faster than the wait does not make the stop faster.

**(c) The turn end moved to `gov/turns.py`** (GOV-2/GOV-3; WIRE-A's "Question
limit", taken over). The record is one `turn_check` event per (session, turn); the
wake is a **sweep over the records** — question events that have neither a wake
reason with their own id (`question:<sid>:<turn>`) nor a hold — so a kill between
the record and the wake loses nothing and a turn is never taken twice (the run
that gave `[1, 3, 3, 4]` took one turn's effect twice). The streak is one SQL pass
over the ledger: islands of question turns broken by a clean turn and by an
owner's release, so the release starts a new count. Past the limit (2) the lane is
held and paged once, and no further wake is recorded. A question turn is not a
"well ended" turn (`reasons.ended_well` waits for one), which is what released
the hold in the middle of a count before.
