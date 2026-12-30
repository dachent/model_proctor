# audit-jc4 — S3-O32's new nodes, the LED-4#7 window, the code rows, the PLN rows

Read at `f6d0c348` (n68), my own worktree, each cut reverted, `git status` back to `?? _read/` only, both `PYTHON*` bytecode names unset, one test process at a time.

Counts: **3 new nodes** from S3-O32 cut by me — 2 red, **1 not red for its rule** (LED-4#7, no line does); **2 PLN nodes** now cited by S11f's n67 — 1 red, 1 PARTLY; the **"18 codes"** the lead names has no artefact at this head (search below), and the nearest measurable answer is a 169-row text check that cannot settle it.

---

## (1) S3-O32's new nodes, my own cuts

| part | node | my cut (not O32's) | literal result | verdict |
|---|---|---|---|---|
| part GOV-1#4 | `test_gov_tick.py::Restart::test_a_restarted_governor_continues_the_ledger_and_closes_once` | `gov/tick.py:1196` `_heartbeat`'s last line `return dict(tracker, local=local)` → `return {}` (the restarted tick's beat suppressed) | `Ran 1 test in 33.935s / FAILED (failures=1)` — `Restart.test_a_restarted_governor_continues_the_ledger_and_closes_once` | AGREE. The node reds, but note how: the beat assertion is `assertTrue(two.heartbeat)` — a dict's truthiness, so any non-empty answer passes. The *restart* sentences (tick number continues, one snapshot per tick, one close) are O32's own cut, not mine; my cut proves the beat's presence only as a non-empty dict |
| part LED-2#5 | `test_gov_settle.py::KindsSettle::test_every_kind_is_looked_up_and_settled_in_one_tick` | `gov/wiring.py:797` the two-side loop `(("code_host", …), ("tracker", …))` → the tracker side only (the approval's object is never looked up) | `Ran 1 test in 21.171s / FAILED (failures=2)` — the whole test and `(kind='approval')` | AGREE |
| part LED-4#7 | `test_gov_settle.py::KindsSettle::test_the_window_holds_on_a_comment_too` | see below | **no cut reds it for the rule it names** | **the node proves nothing about the settle window; it goes** |

### LED-4#7 — what the node actually shows, and why no line reds it as a window

The tick's own record, printed by a temporary `print(body)` in the test (reverted):

```
{'state': 'swept', 'open': 1, 'tried': 1, 'settled': [{'key': 'bvh:comment:eeeeeeeeeeeeeeee',
 'state': 'WRITTEN', 'sent': False, 'outcome': 'OUTCOME_UNKNOWN',
 'reason': 'refused while settling (lease_held); the sweep goes on'}]}
```

`refused while settling (…)` is `RemoteWriter.reconcile`'s `except RemoteWriteRefused` branch (`core/remote_writes.py:1741-1744`), and the refusal comes from the lease, not from the window: `reconcile` wraps every intent in `with self.holding() as lease:`; the test holds a **live** remote-write lease on the same repo, so `holding()` refuses (`core/remote_writes.py:620`) — and if that refusal is skipped, `acquire_remote_write` refuses with the same code (the store's one-lease-per-repo rule). The settle window itself is `_unanswered`'s `if age < self.settle_seconds:` (`:1158`), reached only *after* a lease is taken and a lookup ran; in this fixture neither happens.

The three runs that fix the finding:

| cut | result |
|---|---|
| `holding()`: `raise RemoteWriteRefused(…LEASE_HELD…)` → `continue` (the live lease is skipped) | `Ran 1 test in 16.464s / OK` — the store's own `acquire_remote_write` refuses with the same `lease_held` |
| the reconcile message `f"refused while settling ({exc.code}); …"` → `"could not settle; …"` (code dropped) | `Ran 1 test in 8.047s / FAILED (failures=1)` — the only red |
| the same message with the code kept (`"could not settle ({exc.code})…"`) | `Ran 1 test in 8.898s / OK` — the word `lease_held` is what the test checks |

So the only line that reds this node is the **string** of the reconcile message. Every rule the node claims — the settle window, the lease that ends it, the row that stays `WRITTEN` past it — is unreached: the row is refused at the lease before any look-up. O32's four failed cuts are explained by the same fact, not by a hard rule. The node asserts a message (`lease_held`), and `core/tests/test_remote_writes.py` already covers the lease refusal itself. **Recommendation: remove the node**; if the window must be shown on a non-page kind, the fixture has to reach `_unanswered` with no competing lease — a comment whose reply was never read and whose holder's lease is not held: the answer is then the doubt `(0s, under 60s)`, not `lease_held`.

## (2) "S7b-1's rows for the 18 codes in test_control_codes"

**No such artefact exists at this head, and I will not invent one.** Searched, in this order:

- S7b-1's two commits (`53c032ef`, `81fe2d73`): 14 files, none a rows file, no registry JSON touched;
- `docs/steps/S7b-1.md` whole (294 lines), its "What it ships" and "How each acceptance item is measured" tables: no code table;
- (a path line is redacted for this public copy)
- `docs/controls/registry/*.json`: **169** rows carry a `seed.expect_code`; **none** belongs to a `gov*` module or names S7b-1 (0 rows);
- `core/tests/test_control_codes.py` (263 lines): it *derives* its codes by AST, it has **no table of 18**, and its only literals are 2 `UNREACHABLE` entries;
- `docs/traceability/at-registry.json`, `S11f-A.md`, `judge/`, the plan: no 18-code table.

**What I could measure instead:** across all 169 rows, does the named test's own body even name its code (the string, or its `ifc.NAME`)? **129 of 169 name neither** — e.g. `ctl-pln-1-plan-home` → `test_plan_home.py::Read::test_a_body_without_the_marker_is_refused`, `ctl-cfg-2-settings-preflight` → `test_settings_preflight.py::Cli::test_a_missing_setting_exits_one_with_its_code`. That is not proof of a wrong citation (a code often arrives through a kit or is asserted by `code` generically), and it is not proof of a right one either: **reading cannot settle these rows; each needs the rule's line cut and the node run.** Two I did cut in earlier rounds did red (`calibration_missed_rejection`; `entry_point_not_module`). The lead should say which 18, or hand me the list, and I will cut each in one pass.

## (3) The PLN rows

S11f's n67 has now cited or written them: two parts gained a node, four stay pointers/live-only.

| part | state now | my cut | literal result | verdict |
|---|---|---|---|---|
| part PLN-1#0, PLN-2#0, PLN-4#0 | still no node; the note says "a row pointer ('rows in S-PLN'), not a rule" | — | — | no change: nothing to red, and the note is right that these are pointers |
| part PLN-1#2 | still no node; note: "LIVE ONLY — a challenge by a live provider is first seen on the live sprint" | — | — | LIVE ONLY, as the note says |
| part PLN-3#3 | new node: `core/tests/test_traceability_report.py::CommittedData` | `core/traceability_report.py:1162` the `kind == "gap"` branch's `entry.state = GAP` → `"pending"` (a gap reads as an ordinary row) | `Ran 1 test in 0.252s / FAILED (failures=1)` — `CommittedData.test_a_committed_gap_is_named_and_never_counts_as_coverage` | AGREE — the gap is named and never coverage; the node reds at the state's own line |
| part PLN-3#4 | new node: `packages/arguspilot/tests/test_tick_kill.py::KillAfterTheWrite::test_a_kill_inside_the_page_write_leaves_one_comment_one_row` | (a) `core/remote_writes.py:740` `if held.state == "INTENDED" and result is None:` → `if False:`; (b) `:716` `if stored is not None:` → `if stored is not None and False:` (no key lookup at all) | (a) `Ran 1 test in 15.002s / OK`; (b) `Ran 1 test in 12.531s / OK` | **PARTLY** — the node shows that a killed page write leaves one comment after the restart, but **not** that the key rule forbids a second: both cuts that take the key dedupe out stay green, because the fixture removes the condition (it restores the release file) so nothing re-pages. What holds `len(rows) == before + 1` there is the condition's disappearance, not the one-write-per-key rule |

## To repair

1. **LED-4#7's node goes** (or is re-fixtured to reach `_unanswered` with no competing lease). The string at `core/remote_writes.py:1744` is the only thing it tests. **S**.
2. **PLN-3#4**: either say in the row that it shows the condition's disappearance, or re-fixture so a second page is attempted with the key still on the platform. **M**.
3. **The 18 codes**: name the list (or the file); 129 of 169 code rows cannot be confirmed by reading and each needs a cut. **L** for all 169, **S** for whichever 18.
4. A note: `Restart`'s beat assertion (`assertTrue(dict)`) is weaker than it looks; a check of the file's last line would be the real evidence. **S**.

DONE
