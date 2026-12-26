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
