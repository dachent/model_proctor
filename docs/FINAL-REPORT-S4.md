# The harness, last report: what it does, what it does not, and what is yours

## First page

**What it does today.** It is a governor for coding agents: it hands out a lease — the claim a run holds on a piece of work — keeps a ledger of what happened, takes approvals, and refuses work when a rule is broken. The rules are carried by tests, and most of those tests were cut by an outside reader: the rule was removed from the shipped code, the test meant to catch it was run, and the exact failure was written down. Of the plan's 246 parts, 180 stand that way at this head. The tool that writes the register of checked parts now refuses a part whose own accepted row names a test the register does not hash, so a change to a test that carries a rule moves that part back to "named" by itself.

**What it does not do that the plan promised.** It has never run against a real Jira or Bitbucket: everything was shown on doubles and on GitHub's test machines. In the order they bite in use:

1. Work outside the approved scope can start: the scope check runs at the merge, not at the start, so an agent can spend a whole run on a change nothing will accept.
2. After Stop, work can survive it: a helper process the run started, or a prompt already queued for the host, can still be there, and the page may report some other failure instead of naming what survived.
3. A crash can leave a duplicate on the far side: no test rules out that a run which died after writing to the code host wrote the same object twice.
4. An expired lease can be taken by a new run while the old run's child is still alive, or while its state cannot be read.
5. A lost runner is reported as incomplete and nothing asks for the run again: no request is recorded, and no shipped call starts a second attempt.
6. A speed claim is accepted without timing evidence: the stored record carries no time per arm, and the registered script writes its clock where the claim cannot read it.

**What only a live run or your own settings show.** Whether the owner-registered scheduler really brings a dead governor back. Whether a real parallel CI failure really puts a test on the serial list, and the target workflow really runs it alone. Which states you pick on the first live sprint. Whether a cancel on the real host leaves nothing behind has also to be seen live. Eight parts rest on live records that are now void because the platform setting or file each read cannot be read again.

**What is yours to decide.**

- **(a) Integration into main:** whether `integration/s4` goes into `main` at all — `main` carries the released tree, which has none of these repairs.
- **(b) The merge exception:** an exception you give passes the bar for two reasons only, a path with no rule and work outside the scope. That loosens a gate on your word; it is the bar's one exception.
- **(c) A reviewed false alarm:** one calibration control (ctl-6) answers "calibration record names no corpus" on `main`; the repaired record is not there yet, so the runner exits red for a reason already understood.
- **(d) A rule conflict:** the plan allows a configured fallback model and also requires a dead model to fail the start-up check. Both cannot stand. Is a dead fallback model a stop or not? The code today refuses only when neither the model nor its fallback answers.

**What is repaired first after the merge.** The third step of Stop: its step list names a word the stop itself refuses (`gov/upkeep.py:194` against `gov/stop.py:287-291`), so a stop that is not quiet after its second pass ends as given up, with a page that hides the real reason.

**Not a decision: the year-end test.** One test compares a UTC timestamp's year with the local year, so it reads red after 18:00 local on 31 December. That is a test defect; the file is pinned and the fix belongs to its owner.

The details follow.

## The number, and what each step of it rested on

| at this head | |
|---|---|
| parts of the register | 246 — **180 checked** · 52 named, no cut · 8 void record · 6 owed to a step |
| what a checked part rests on | one whole row of an outside reader's file that names the part, accepts it, names the cut it removed, and whose cited tests hash the same in this tree (every cited node is in the part's list, with its hash) |
| the chain | 197 at `3e9e7e74` (the last consistent head) → 139 after the recount of S4-O52 entered 83 parts on "the code looks the same" → 197 at `33669eb3` (56 kept their own receipt + 141 came back through a new cut) → **180 now** |
| why it fell by 17 | the 57 parts that had kept an older receipt were cut again, all at `33669eb3`, by an outside reader: 40 stand (39 count as checked; the 40th is the void record below) and **17 fell** (12 partly, 5 not proven), each open with the reader's own reason |
| the pass | `recut-re-1..4` and `recut-rf-1` stand verbatim beside the register; the record names 229 parts — 181 enter from a PROVEN row, 48 stay open |
| head | `b0fe53f0`, branch `step/S4-train9` |
| shipped report | `NO GAPS, 68 pending: 63 lesson row(s), 37 row(s) of 5.1, 14 extra row(s), 144 #121 id(s) -- covered now 46, partly covered 58, named not checked 8, pending on a step 2, receipts 15 (15 void), read not cut 0, gaps 0` (exit 0) |
| the part recount | `tools/recount_parts.py`: `{"parts": 246, "states": {"checked": 180, "named": 52, "void": 8, "remaining": 6}}` |

Both numbers come from commands whose arguments are the plan, the issue contract and this tree; the second reads each part with the report's own rule (`_part_state`) and counts the answers.

## What a checked part is here, and what the guard sees

A part is `checked` on one whole row of a reader's file, and nothing else: not the author's word, not a heading, not a header, not a neighbour's row, not a verdict of partly or not proven. The row must name the part, point at its own line, name a cut and carry an accepting verdict.

**What the guard sees, and what it does not.** It hashes the test files the part's list names — now every test node the accepted row cites — and the core modules those tests import directly. It does not look at the cut itself: the line the row quotes can move inside the product, or its condition can be replaced, and the part keeps its verdict. So a checked part is a reader's cut, quoted and hash-bound to its tests; it is not proof that the rule cannot fail another way, and the recut did not re-run the cuts it entered. Findings 1 and 2 of the disproof are accepted, and this report claims nothing beyond them.

## What is open, by the half that is missing

Every open part, one line each, grouped as the disproof groups them. The reason is the reader's own, shortened.

**Product or shipped wiring — the product does not do the clause at any shipped path (19).**

- part `AB-1#8` — a lost runner gives INCOMPLETE but nothing asks for the repeat: the comparator records no request and no shipped call starts a run.
- part `AUT-4#2` — a start has no changed set, so "an item outside the ruled scope is not dispatched" can only be answered at the merge bar.
- part `CLO-1#3` — no shipped path reaches the closure-record invalidation.
- part `COU-3#2`, `RUN-3#1` — no shipped path reaches the publish gate.
- part `CTL-1#3` — a control's acceptance test runs beside the seed, never against the seeded violation; a control whose test passes while its seed is refused reports live.
- part `CTL-7#4` — the turn renderer is called with no fault counter, and the record keeps the halt and the notice, not a count.
- part `GOV-5#2` — a live fallback satisfies the route rule, but a seat with one dead leg passes; the plan allows the fallback and requires the failure (decision d).
- part `LED-2#6` — the governor groups custody exports with tracker work and offers no custody adapter in its settle loop.
- part `LED-6#2` — no product code records the governor's own prompt.
- part `PLN-5#2` — a ticket label has no carrier: the ticket view names key, state, revision, title, body, dependencies and the plan locator, and no labels.
- `PUB-1d#1` — no timing of an arm reaches the claim's evidence.
- part `STO-1#1` — the worker entry points use a different path resolver from the one the plan names, and no node covers all worker writes.
- part `STO-1#6` — no shipped caller passes the agent role, so the agent-install refusal cannot be reached from shipped code.
- part `STO-3#2` — the probe always writes a fresh name; nothing probes an overwrite.
- part `STO-3#3` — the custody-deletion manifest guard has no caller, and no shipped code deletes inside custody.
- part `STO-4#1` — the state service refuses a blocked lane before its custody guard, and the incident's target is the transcript, never the ticket the guard receives.
- part `TRK-2#1` — the Bitbucket half: only the test-only double holds every contract case, and no live Bitbucket run exists.
- `per-id table#3` — a missing disposition fails the report and the shipped command exits 1, but no shipped caller consumes that exit.

**Live run or the owner's settings — only a real run shows it (4 named, 8 void).**

- part `CTL-5#3` — a parallel CI run's load failure, and the target workflow scheduling the serial list alone, are a real CI run; the local producer and gate stand.
- part `GOV-1#5` — the definition and its restart count are observed; the owner-registered scheduler bringing a terminated governor back is live.
- part `PLN-3#2`, `PLN-3#3` — the plan race and CI recovery are shown; the sentence also requires the owner's own states on the first live sprint.
- part `CTL-3#2`, `CTL-3#3`, `MRG-1#2`, `MRG-1#3`, `MRG-5#1`, `MRG-5#2`, `MRG-5#5`, `STO-1#9` — eight live records are VOID: the platform setting or file each names cannot be re-read, and the release's own tries were a scratch install. `MRG-1#3` has a PROVEN row at this head (`recut-re-4`) and stays void anyway: a record, not a row, answers that part.

**Test too narrow — the rule exists, the node does not reach it (29).**

- part `GOV-1#3` — the smoke's floor counted from starts that really happened: the smoke ledger recorded two starts at cap three because its reader added a pending slot to the lane the same pass started.
- part `GOV-4#1` — zero processes and tasks across the session tree: keeping only the last host session in cancel and read-back leaves every named assertion green.
- part `GOV-4#2` — the cancel-pass read-back carries the host's queued prompt, but turning off `include_background` on the shipped cancel leaves the assertions green.
- part `LED-2#1`, `LED-2#5` — the child in the kill fixture is a fixture calling the send; the governor itself is never killed, so disabling even its page write stays green.
- part `LED-3#2` — the nodes exercise the resolver and a self-labelled spool record; none observes the direct-write probe or an origin established independently.
- part `LED-4#3`, `LED-4#4`, `LED-4#5`, `LED-4#7`, `LED-4#8` — the kill point is a replacement for the governor's send sequence; the all-kinds loop takes its list from the product, a host double counts keys rather than objects, and the shipped pass can omit a whole kind without either named test failing.
- part `PLN-5#1` — the pause needs a material edit and the line sent in the page; the resume half's equivalence is false: on reversion the watch records REVERTED, the pause still returns the last material digest, and resume reads the restored home.
- part `STO-2#3` — the next start reclaims a dead holder, but no named start case keeps an expired lease with a living or unreadable child.
- part `CFG-1#2` — fixture target loading, init and the real-target omission have reds; changing the workflow bundle's deferral destination stayed green.
- part `CFG-2#1` — the direct tests catch a fresh settings refusal being ignored; in the mission the dispatch returns on an earlier refusal before the settings gate, so the mission does not show that the reading stopped the target.
- part `CTL-1#5` — the missing-record and refused-record reds use a synthetic merge control and do not establish a reviewer-written violation for the other families; the committed pending file still lists all four.
- part `CTL-8#3` — the standalone init and hook-install tests catch changed target files; the onboarding mission checks its own record and never compares the target's agent files.
- part `GOV-7#1` — one pass detects a failed required check and opens a repair ticket; all four tests still pass with new lane starts disabled, so opening the repair lane in that pass is unproved.
- part `MRG-3#3` — the manifest accepts an injected held lease; the shipped hook can refuse every push and this test still passes.
- part `PLN-3#4` — changing the table to say the remaining boundaries passed, and changing one id from superseded to deferred, both stayed green; only the generic deferral-source requirement produced an assertion failure.
- part `STO-1#5` — the launch-definition assertion lost its cache prefix and went red; the payload test ran only with import isolation in place, so there is no import red.
- part `STO-1#7` — real write probes detected a writable control and refused writes to locked files; replacing the owner-rights grant with a second grant to the login stayed green, so the fixture is not shown to carry owner rights.
- part `STO-1#12` — the start-up checks went red; the child's planted-cache assertion stayed green under that cut because its own launch still supplied isolation.
- part `E2E-1#1` — the fixture plan gate, blocked dispatch and two-host bundle each have an assertion red; removing all four first-live-sprint destinations stayed green.
- `per-id table#1`, `per-id table#2` — a missing or unresolved AT is detected when a row claims one, but replacing an id's AT with a sourced drop passes every named test.
- part `PLN-2#2` — the governor test shows a redraft carrying the objection; the recorded mission publishes the revision itself, so exactly one governor-driven send-back remains unproved.
- part `PLN-4#1` — the expiry rule produced a red assertion; the forged-assignment test passed with signature verification intact, so the bypass is not shown.
- part `PLN-4#2` — the recorded mission reads the challenge and rejects the first digest, then its fixture publishes the revision; it still passes with every governor redraft held.

**A step owes it (6).** `MRG-3#7` (V1), `PLN-1#1`, `PLN-2#1` (S-PLN), `PLN-1#3` (S-E2Eb), `RUN-4#2`, `TRK-2#2` (S11f). The plan's own step closes them.

## The controls, and the count that stands

`seed_runner --all` at `33669eb3` (T-7's run, the only all-control run at a head that carries these repairs) reports **171 controls: 170 live, 1 inert** — `ctl-6-calibration-input-missing`. Its calibration record names no corpus and no corpus digest, so the check answers `calibration_corpus_unbound`; the frozen inert list is empty, so the runner answers `inert_unfrozen` and exits 1. The repaired record is not on `main` yet (decision c). This lane adds no control and changes no control's path beyond the recount tool, whose own control is seeded and twinned separately.

## What the second pass changed, and what it did not

- **The listed tests (finding 1).** The part's list now names every test node its accepted row cites, and the writer refuses a row that cites a node the list leaves out. 33 accepted rows cited a test file the list did not name before this pass; the register now hashes every cited node. Red first, at the command: `AssertionError: 0 != 1 : the command accepted a row naming an unnamed node`.
- **The writer's own promises (finding 9).** A second run that changes nothing now touches no byte and no time (measured on the real register: `written 0, unchanged 229`, same size, same modification time); the crash test kills the writer with `os._exit` between two parts in a child process and shows the register untouched and no temporary file left; an open row whose review cannot be read is held by name, not written as read. Red first: `AssertionError: 0 != 1 : an unread review was taken as read` and `AssertionError: 1798784856722422300 != 1798784856518927700 : the second run rewrote the register`.
- **The receipt part.** `MRG-1#3` enters from a PROVEN row and still answers void, because a live record governs it; two tests that asserted "entered means checked" now name that exception instead of failing on it.

## The limits of the release, carried

- **The merge exception loosens a gate, by two reasons only** (`paths_unruled`, `scope_outside`); any other refusal keeps a merge out.
- **Nothing here was ever run against a real Jira or Bitbucket.** The adapters' conformance runs are fixtures.
- **The publish gate believes its caller**: it reads its status, probe, trigger, ref and ticket state from hand-typed JSON, with no live read-back.
- **Owner messages in a session log cannot be attributed**: no product path records the governor's own prompts, so the count of owner input is not what it says.
- **A gate's platform verdict is the string in the record**; nothing re-reads the platform.
- **Provenance: part of the behaviour corpus cannot be re-derived** — its archive root is gone, so those rows read NOT MEASURED, never passed.
- **A child process can reach the user's home**; nothing stops it writing outside its seeded home.
- **`require_blocking` has no caller**; the calibration gate is enforced through the registry check instead.
- **The pusher of the G0 commit is not stated by the platforms**; the pin records repo, ref and commit, and claims no account.
- **A watch request naming another open session** puts that session to sleep once; the spool carries no independent writer identity.
- **An unsettled wake whose host never answers shows only in the pass's JSON**; there is no page after the window.
- **A replacement session gets its start prompt while the old wake is open.**
- **After a crash behind an upgrade's switch**, the operator commands stay on the old release until the next install.
- **The release rollback is two outcomes, not one** (finding 9): a preparation refusal exits 2 and a rollback after a failed first pass exits 4, so an operator script sees different results where one was claimed.
- **One automatic check lost reach in the train** (finding 10): the two real-binary assertions of the discovery check now live in a manual program absent from CI; a fake still exercises the ordinary suite.
- **The guards' readers are outside models from two vendors**, never the builders; the lead alone read the last two small repairs.
- **One lane once wrote around the push scan** with three harmless digests. They are not in the history of this branch or of `main`; two unused public branches, `step/S4-O49` and `step/S4-train6`, still hold that commit — harmless, and known. The push path was not changed.

## Not repaired here, and why

- **The third Stop step** (`gov/upkeep.py:194`, `gov/stop.py:287-291`) is a product file; it is the first repair after the merge.
- **The year-end test** is pinned (`core/tests/test_readiness.py`) and its red is the clock.
- **The 66 open parts** each need a reader's new row, the owner's live run, or a product change this lane may not make. No test was written to make a silence look like a rule.
- **No whole-suite run, no smoke and no all-control seed run**, by the brief.

Measured head: `b0fe53f0` (branch `step/S4-train9`). The commits after it add this report and the sprint's declaration, and no product file, register row or test.
