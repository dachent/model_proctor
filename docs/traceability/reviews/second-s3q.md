Read-only reading of changed rules on `origin/step/S3-train11` (`126a7602`), and
of `origin/step/S3-N6` (`7533a312`, the current head — none newer exists) against
`b4dc7097`. Every run has `PYTHONDONTWRITEBYTECODE` and `PYTHONPYCACHEPREFIX`
**unset** (`env -u … python -m unittest <one node>`); no whole files; the tree was
restored after every mutation (`git checkout -- <file>`).

# (1) GOV-6, the parts S7b-1 names for me

| part | verdict | the literal run |
|---|---|---|
| **GOV-6#5** "over-cap dispatch refused" (`test_gov_join.py::K4CapAfterStart`) — the note says "a start records its own reading … which is this node's clause" | **DISAGREE** | with `_at_the_reading` → `return True` (the note's arm off): `K4CapAfterStart` **Ran 1 test in 16.609s OK**. The rule is carried by **another** node: `core/tests/test_cap_meter.py::SameSecond::test_an_ended_start_in_the_readings_own_second_does_not_eat_the_cap` → **Ran 2 tests … FAILED (errors=1)** — `cap_exceeded: lane lane-a, session sess-b: 1 start(s) of 1 are already used by this reading`. So the citation is wrong, not the rule |
| **GOV-6#6** "injected free space below the 50 GB floor pauses dispatch in one tick" (`test_cap_meter.py::Readings::test_the_disk_floor_pauses_in_one_tick`) | **AGREE** | the floor is `quota.py:122`, not the cap's disk term (my first mutation, `cap_meter`'s `slots = (free - 0) // lease`, left the node **OK** — a wrong root); at `quota.py:122` `elif free_bytes <= floor:` → `elif False and free_bytes <= floor:`: `Ran 1 test in 0.231s FAILED (failures=1)` |

**The attacks on the reading's note** (`_slot_counts` / `_at_the_reading`, the
meter's own private call over hand-made rows, same second):

```
an ENDED row under THIS reading, same second : (1, 1)   counts
an ENDED row under an OLDER reading (same sec): (0, 0)   not counted (the rule)
an ENDED row with NO note (no origin)         : (1, 1)   counts — fail-safe
an ENDED row with a broken note (not JSON)    : (1, 1)   counts — fail-safe
an ENDED row with a note that is a JSON list  : (1, 1)   counts — fail-safe
an ENDED row naming a reading nobody has      : (0, 0)   does NOT count
a HELD row under an older reading, same sec   : (1, 1)   a held start always eats
five ENDED rows under an older reading        : (0, 0)
the same, under THIS reading                  : (5, 5)
```

- **An ended start under THIS reading still counts** — `(1, 1)`, and a held start
  under an older reading counts too: the cap cannot be padded by endings.
- **A broken note counts** (no origin = the same as no note); **a note naming a
  reading nobody has does not** — one escape per such row. It is only reachable by
  a write to `slot_leases` itself: the meter writes `_reading_note(decision.reading_id)`
  (a real id), and `LeaseStore.acquire_slot`'s `note` is the caller's — the two
  product callers are `cap_meter.request_slot` (a real id) and
  `session_host.take` (no note at all, so counted). A forged note is a same-login
  write, not a product path.
- **The older-decision race — how many over the cap at most: through the shipped
  path, none (0).** `request_slot` re-decides **inside** its exclusive lock
  (`decision = self.decide(now)` before the count and the insert, and the count is
  repeated after the insert with a back-out), so a slot can never be stamped with
  a reading that has already been superseded; a row stamped with an older reading
  was taken **before** that reading existed, and the older reading's interval
  already charged it. By a direct store write with a forged note, **1 per row** —
  the cap is per-second, and the writer holds the store.

# (2) CTL-4 with S3-O18 — does any path still write into the project?

The hook is `.githooks/pre-push:28` `if ! python -B "$SCAN" …`. A fresh project
(the shipped hook and engine, a bare remote), `git status --porcelain --ignored`
around each:

```
before:                   (empty)
--- an accepted push ---   rc=0   after accepted:   (empty)
--- a refused push ---     rc=1   after refused:    (empty)
--- --probe ---            rc=1   after --probe:    ?? core/__pycache__/
--- --record ---           rc=1   after --record:   ?? core/__pycache__/
find: ./core/__pycache__  ./core/__pycache__/hooks_check.cpython-310.pyc  ./core/__pycache__/scan_engine.cpython-310.pyc
```

**DISAGREE with the item as it stands.** The **push** is clean (both ways), which
is O18's own fault fixed; but the **launch-side verbs the harness documents still
write into the project**: `python core/hooks_check.py --repo <repo> --record` (the
exact command the launch's refusal prints) and `--probe` leave
`core/__pycache__/` — the same fault, one entry over, and the next `git add -A`
commits it. The interpreter that runs them has no `-B` (only the hook's shell line
has one). `--record` also exited **1** here (the probe answered
`hook_refused_clean`, yet the record was written) — named, not chased.
The smallest repair: the documented CLI invocations too (`python -B`), or a
`sys.dont_write_bytecode = True` at the top of `hooks_check.py` (it is the module
whose import writes the cache).

# (3) STO-2 with S3-N6 — the rule and the old node, word for word

The old node at **`b4dc7097`** (`core/tests/test_lease_store.py:509`):

> `def test_a_reused_number_with_a_living_child_holds(self):`
> `"""B1 (round 5): in doubt the lease is held, not freed.` *The recorded parent
> is gone, its number is now a younger process, and an older child of the
> recorded process is alive: the lease is held, and the lead's release_overdue is
> the way out.*
> … `created(root_pid) → "9000"  # younger than the recorded parent`,
> `times = {child_pid: "1000"}`, `running(root_pid) → True  # the number now names
> another process` … `self.refuse(ifc.LEASE_CHILD_ALIVE, self.store.reclaim,
> lease.lease_id, ())`; `release_overdue(…) → "released"`.

The rule at **`7533a312`** (`core/lease_store.py`, `_descendants`):

> `if parent_created is not None:` … `current = ifc.process_creation_time(parent)`
> … `if current is not None and current != parent_created: continue`
> — the number was reused, so **nothing below it is walked**;
> and for a child: `elif parent_created is not None and _creation_shape(child_created)
> and _creation_shape(parent_created) and int(child_created) <= int(parent_created):
> pass` — a candidate not younger than its parent is "a number reused".

The same scene at `7533a312` is now `test_a_reused_number_with_a_living_child_does_not_hold`
→ `self.assertEqual(self.store.reclaim(lease.lease_id, ()).state, "reclaimed",
"a reused number's child held the lease")`.

**DISAGREE** with the RECEIPT r26 sentence ("not ours only when PROVEN the new
holder's child; else held"). The scene proves only that the **parent's** number
was reused; the child is older than the new holder (`"1000"` against the new
holder's `"9000"`), so it is not the new holder's child — it is the recorded
process's own child, and the sentence says it must hold. The new first arm never
asks whose child it is: it skips the parent and the whole subtree goes with it, so
a living child of our own dead process is discarded (`"reclaimed"`). The second
arm is not a proof either: a child created in the same clock tick as its parent
(`<=`) is a real child and is passed over. Smallest repair: keep the skip for the
*new holder's own* subtree and hold any descendant **older** than the new holder's
creation time (the old node's scene), i.e. `if current != parent_created:` walk
the children anyway and hold those with `child_created < current`.

DONE
