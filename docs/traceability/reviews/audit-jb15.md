# J-b r24 — the three parts O64 moved once more, at c9e28fa1

Tree: own clone detached at `c9e28fa1` (`step/S3-train12`, PR 207 declaration; `cfc76aee` is in it — `core/remote_writes.py`'s last commit). The r23 cuts, unchanged. One process at a time; every node green before its cut; tree restored and clean. Driver: `judge/jb15_cuts.py`; raw under `(a path line is redacted for this public copy)`.

| part | the r23 cut at c9e28fa1 | literal result | red for the same reason? |
|---|---|---|---|
| part PLN-3#3 | `core/plan_publish.py:404` `if home is not None and home.version != base_version:` → `if False:` | `Publish` `Ran 11 … FAILED (failures=1)` — `test_a_base_version_that_is_no_longer_the_home_is_conflict` line 223: `AssertionError: 'unverified' != 'conflict'`; `Dispatch` `Ran 6 … OK` | **yes** — the moved home is published over and the answer comes back `unverified` instead of `conflict`; `Dispatch` was green in r23 and stays green (another clause) |
| part MRG-4#5 | `packages/arguspilot/gov/bar_hook.py:758` `if not ended:` → `if True:` | `Expiry` `Ran 3 … FAILED (failures=1)` — `+ ['grant_expired'] : []` | **yes** — the expired reliance is never revoked, so the revoked list is empty |
| part MRG-4#6 | same cut | `Killed` `Ran 2 … FAILED (failures=2)` — `+ ['grant_expired'] : []`; `Unread` `Ran 1 … OK` | **yes**, same diff; `Unread` was green in r23 and stays green (an unreadable register claims nothing and revokes nothing) |

Baselines at `c9e28fa1`, all `OK`: `Publish` `Ran 11`, `Dispatch` `Ran 6`, `Expiry` `Ran 3`, `Killed` `Ran 2`, `Unread` `Ran 1`.

## Does the longer reason text in `core/remote_writes.py` change anything here?

**No.** The O64 text has two carriers — the lease refusal at `core/remote_writes.py:672` (raised as `RemoteWriteRefused`) and the settle outcome's `why` at `:1966-1971` (which reaches `wiring.settle_writes`' 800-char `reason` and then the tick report). None of the three parts' nodes reads either:

- the three test files never mention the settle body, a lease refusal or `is held by`; `test_plan_publish.py`'s "settled" phrases are the writer's own read-back (`settled from the read`), a different path;
- `plan_publish.py:420` does embed an outcome's `why` in a publication's detail, but that is the **send** outcome's `why`; O64 changed the *settle* outcome and the *lease* refusal, not the send's;
- the grant-expiry nodes read the tick's `revokes`/`pages`, not a settle reason.

So the three rows redden exactly where they did in r23, on the same assertion, and the longer text neither carries nor masks any of them.

Counts: parts **3 of 3**, cut applications **3**, node runs **5**; red **4**, green **2** (the same two nodes that were green in r23, for their own reasons).

DONE
