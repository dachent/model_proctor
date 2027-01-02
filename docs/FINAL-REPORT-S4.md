# The harness, last report: what it does, what it does not, and what is yours

## First page

**What it does today.** It is a governor for coding agents: it hands out a lease — the claim a run holds on a piece of work — keeps a ledger of what happened, takes approvals, and refuses work when a rule is broken. The rules are carried by tests, and most of those tests were cut by an outside reader: the rule was removed from the shipped code, the test meant to catch it was run, and the exact failure was written down. Of the plan's 246 parts, 184 stand that way at this head. The tool that writes the register of checked parts now refuses a part whose own accepted row names a test the register does not hash, so a change to a test that carries a rule moves that part back to "named" by itself.

**What it does not do that the plan promised.** It has never run against a real Jira or Bitbucket: everything was shown on doubles and on GitHub's test machines. In the order they bite in use:

1. A crash in the middle of a git push is not shown to be safe. For approvals, comments, pages, plans and status changes the governor was really killed right after the write, and the restart left one object and one record. The push of the merge train was never tested that way, and six parts stay open for it.
2. Two test runs of different kinds may hold the same folder at once: no test shows that a targeted run is refused while a full run holds the tree. An expired lease with a living or unreadable child is refused, and that is shown.
3. A red `main` gives you one message per commit and nothing more: no repair work is started by itself. It needs a ticket with an approved plan first.
4. After Stop, a helper that cleared its own environment, or that starts a child in the instant between the process list and its own reading, is not found. Everything else the session started is named and ended, by the session's own id.
5. A lost runner is reported as incomplete and nothing asks for the run again: no request is recorded, and no shipped call starts a second attempt.
6. A speed claim is accepted without timing evidence: the stored record carries no time per arm, and the registered script writes its clock where the claim cannot read it.

**What the last repairs closed.** Work outside the approved scope is refused at the start, not only at the merge. Stop runs its third step, ends the session's own processes and background work, never another session's, and says "stopped" only after a look that found nobody. A merge run that dies, hangs or writes a broken result file is noticed, and its conditions stay open until a later run really answers.

**What only a live run or your own settings show.** Whether the owner-registered scheduler really brings a dead governor back. Whether a real parallel CI failure really puts a test on the serial list, and the target workflow really runs it alone. Which states you pick on the first live sprint. Whether a cancel on the real host leaves nothing behind has also to be seen live. Eight parts rest on live records that are now void because the platform setting or file each read cannot be read again.

**What is yours to decide.**

- **(a) Integration into main:** decided. The three sprints are in `main`, and you told the agent to finish and merge this last set.
- **(b) The merge exception:** an exception you give passes the bar for two reasons only, a path with no rule and work outside the scope. That loosens a gate on your word; it is the bar's one exception.
- **(c) Nothing to decide any more:** the control ctl-6 could not run its healthy example, because the push scan took the checksums of three made-up samples for keys. The example now brings two samples of its own and needs no exception in the scan.
- **(d) A rule conflict:** the plan allows a configured fallback model and also requires a dead model to fail the start-up check. Both cannot stand. Is a dead fallback model a stop or not? The code today refuses only when neither the model nor its fallback answers.

**What is worth doing next.** A test that kills the governor during the merge train's push: it is one missing test, and it holds six open parts.

**Not a decision: the year-end test.** One test compares a UTC timestamp's year with the local year, so it reads red after 18:00 local on 31 December. That is a test defect; the file is pinned and the fix belongs to its owner.

The details follow.

## The number, and what each step of it rested on

| at this head | |
|---|---|
| parts of the register | 246 — **184 checked** · 48 named, not proven · 8 void record · 6 owed to a step |
| what a checked part rests on | one whole row of an outside reader's file that names the part, accepts it, names the cut it removed, and whose cited tests hash the same in this tree (every cited node is in the part's list, with its hash) |
| the chain | 197 at `3e9e7e74` (the last consistent head) → 139 after the recount of S4-O52 entered 83 parts on "the code looks the same" → 197 at `33669eb3` (56 kept their own receipt + 141 came back through a new cut) → 180 at `b0fe53f0` → **184 now** |
| why it fell by 17 before | the 57 parts that had kept an older receipt were cut again, all at `33669eb3`, by an outside reader: 40 stand (39 count as checked; the 40th is the void record below) and **17 fell** (12 partly, 5 not proven), each open with the reader's own reason |
| the pass | `recut-rg-1..6` and `recut-x-15k` stand verbatim beside the register: the last repairs changed files that 27 accepted parts are hashed on, so those were cut again (all 27 stand), and 11 more were read for the first time after their repair (4 stand, 7 stay open). The record names 229 parts — 185 enter from a PROVEN row, 44 stay open |
| head | `bd4626e9`, branch `step/S4-train10` |
| shipped report | `NO GAPS, 65 pending: 63 lesson row(s), 37 row(s) of 5.1, 14 extra row(s), 144 #121 id(s) -- covered now 49, partly covered 57, named not checked 6, pending on a step 2, receipts 15 (15 void), read not cut 0, gaps 0` (exit 0) |
| the part recount | a recount of the parts with the report's own rule (a script of the work folder, not in this repository): `{"parts": 246, "states": {"checked": 184, "named": 48, "void": 8, "remaining": 6}}` |

Both numbers come from commands whose arguments are the plan, the issue contract and this tree; the second reads each part with the report's own rule (`_part_state`) and counts the answers.

## What a checked part is here, and what the guard sees

A part is `checked` on one whole row of a reader's file, and nothing else: not the author's word, not a heading, not a header, not a neighbour's row, not a verdict of partly or not proven. The row must name the part, point at its own line, name a cut and carry an accepting verdict.

**What the guard sees, and what it does not.** It hashes the test files the part's list names — now every test node the accepted row cites — and the core modules those tests import directly. It does not look at the cut itself: the line the row quotes can move inside the product, or its condition can be replaced, and the part keeps its verdict. So a checked part is a reader's cut, quoted and hash-bound to its tests; it is not proof that the rule cannot fail another way, and the recut did not re-run the cuts it entered. Findings 1 and 2 of the disproof are accepted, and this report claims nothing beyond them.

## What is open, by the half that is missing

Every open part, one line each, grouped as the disproof groups them. The reason is the reader's own, shortened.

**Product or shipped wiring — the product does not do the clause at any shipped path (19).**

- part `AB-1#8` — a lost runner gives INCOMPLETE but nothing asks for the repeat: the comparator records no request and no shipped call starts a run.
- part `GOV-7#1` — a red `main` opens one page per commit; no repair lane is started, because a lane needs a ticket with an approved plan.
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

**Test too narrow — the rule exists, the node does not reach it (25).**

- part `GOV-1#3` — the smoke's floor counted from starts that really happened: the smoke ledger recorded two starts at cap three because its reader added a pending slot to the lane the same pass started.
- part `LED-2#1`, `LED-2#5` — the governor itself is now killed after an approval, a comment, a page, a plan publication and a status write; the merge train's push is not among them, and removing that push leaves the named tests green.
- part `LED-3#2` — the nodes exercise the resolver and a self-labelled spool record; none observes the direct-write probe or an origin established independently.
- part `LED-4#3`, `LED-4#4`, `LED-4#7`, `LED-4#8` — the same five kinds; the other seven (`anchor_post`, `custody_export`, `field_write`, `pr_merge`, `pr_open`, `prompt`, `push`) have no governor kill, and a push left in doubt is never confirmed by itself.
- part `PLN-5#1` — the pause needs a material edit and the line sent in the page; the resume half's equivalence is false: on reversion the watch records REVERTED, the pause still returns the last material digest, and resume reads the restored home.
- part `STO-2#3` — the refusal and the reclaim of an expired lease are shown through the launcher; giving targeted runs a lease scope of their own leaves both tests green, so a targeted delegate refused by a full run is not shown.
- part `CFG-1#2` — fixture target loading, init and the real-target omission have reds; changing the workflow bundle's deferral destination stayed green.
- part `CFG-2#1` — the direct tests catch a fresh settings refusal being ignored; in the mission the dispatch returns on an earlier refusal before the settings gate, so the mission does not show that the reading stopped the target.
- part `CTL-1#5` — the missing-record and refused-record reds use a synthetic merge control and do not establish a reviewer-written violation for the other families; the committed pending file still lists all four.
- part `CTL-8#3` — the standalone init and hook-install tests catch changed target files; the onboarding mission checks its own record and never compares the target's agent files.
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

`seed_runner --all` at `33669eb3` reported 171 controls: 170 live, 1 inert (`ctl-6-calibration-input-missing`, whose healthy example carried no calibration record). The example now carries its own two-sample record, measured over the shipped scan engine; the refused sample is a copy of a file already on the reviewed list, pinned by sha256. The control answers live.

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

- **The year-end test** is pinned (`core/tests/test_readiness.py`) and its red is the clock.
- **The 62 open parts** each need a reader's new row, the owner's live run, or a product change this lane may not make. No test was written to make a silence look like a rule.
- **Small faults the readers named and this release keeps**, each rare and each found by attack, not in use:
  - *Stop:* a recorded root that is gone before the first pass hides its children; ending a recorded root also ends an unrecorded child of it; a reused process number can name a stranger's children; an unreadable birth time loses a leaf. These four need a launcher that records lane processes, and none does today. The governor's own host program is left alone by its number only. A host program restarted from inside a lane's command carries that lane's id. An environment above 64 KB is read in part. The message for an unreadable process gives a count, not its number. A program of another login that an administrator can open but not read is left alone, whatever id it carries.
  - *Stop, rarer:* an unsettled lane does not keep a cancel open; a cancel by sprint name misses a lane without a session; a child without a dispatch target stays idle after a hold is released.
  - *Merge runs:* episode counts are shared between repositories of one state folder; a dry run counts as passing the lease; switching a state folder to another repository between a run and its reading sends its page to the wrong one; a folder that cannot be listed, with an open queue, still starts a run; a configuration named like a report can be swept.
  - *Scope:* a wildcard approval lets a look-alike name through at the merge; patterns with brackets or braces start and are named; two paths that differ only in letter case share their attribution.
  - *Records:* seven kinds of write have no producer yet; a stale queued code can raise while it is withdrawn; an older flat records folder is not upgraded, and two upgrade cases from the revision just before this one are open.
- **The counts here are from the branch.** The full suite runs on GitHub's machines for the merge.

Measured head: `bd4626e9` (branch `step/S4-train10`). The commit after it adds the register, the readers' files, the counts and this report, and no product file or test.
