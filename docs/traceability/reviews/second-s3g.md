# Reading of r17's repairs: the withdrawal, CTL-4's four parts, the hook under real pushes

The reader's own sections, in order (A the withdrawal part, B CTL-4, C the push cases, D the launch, E the findings list, F the mutations and the repairs it would make). Written by the lane's script from the reading.

## Reading of LED-4#9 — "and before its result row" (the withdrawal's own row) — A

- words: **AGREE.** `packages/arguspilot/tests/test_s3f_ledger_kills.py` (3 tests, green at `5ca1a911`) covers exactly the event the first reading found missing, through a real process and the platform in a file (`ledger_child.py`):

- `TheWithdrawalKill::test_github_completes_the_withdrawal_s_own_row` — a withdrawal killed after its check landed: one object, the row `WRITTEN`/`OUTCOME_UNKNOWN`, the key parsed as `WITHDRAWN`; the restart's read completes it `CONFIRMED`/`LANDED` with `read_back == body_hash` (so the row rests on a hash read, not the attempt mark) and one object only.
- `::test_bitbucket_completes_the_withdrawal_s_row_from_the_state` — the state's own answer (our approval absent) completes it, `remote_id` **false** (the row claims no object — r17 (1)), and the read-back names the state.
- `TheFindingsKill::test_the_findings_row_is_completed_at_the_code_host` — the findings `status_write`'s object on the code host; the restart asks it there and completes the row with the hash read and one object.

**The mutation that makes it red** (measured): both `_approval_found`s' `body_hash=` → `None` (in `packages/arguspilot/bar/hosts.py`) — `test_s3f_ledger_kills` **red** at `test_github_completes_the_withdrawal_s_own_row` (`read_back` no longer equals the hash; the row would rest on the mark). The same mutation leaves `test_bar_approval_hosts` green for the *sent* rows, which is the point of the new node.
- part: LED-4#9

## Reading of CTL-4 — "hooksPath and seeded bad commit checked at start and pre-push; CI repeats" — B

- words: The row, word for word, from the plan (5 #31): "hooksPath and seeded bad commit checked at start and pre-push; CI repeats". Its four parts, each against the named code:

1. **hooksPath checked at the start — AGREE.** `packages/arguspilot/launch_gate.py:225-240` (`_hooks`): `hooks_check.check` and a code outside `NO_REPOSITORY` is `LaunchRefused("hooks_refused")`; an unset path, a missing/empty hook or an unreadable config refuses by name; a tree that is not a repository is recorded and the launch goes on. Shown by `core/tests/test_hooks_check.py::Config` and `packages/arguspilot/tests/test_launch_gate.py`.
2. **the seeded bad commit checked at the start — AGREE.** The launch makes the record when none stands (`launch_gate.py:240-250`), and `hooks_check.record` → `probe` (`core/hooks_check.py:467-700`) is now a **real push**: a throwaway worktree of the project's HEAD, a bare folder, the project's own hooks forced, the engine's own bad shapes with random values and random file names, a bad commit buried under a clean tip, and a clean twin that must land. The engine and the probe must agree (`probe_gate_disagrees`), so the E2E-B marker attack has nothing to special-case. Red first: the `S3-O11` commits' own tests (`test_history_on_another_remote_is_read_for_this_one`, `test_a_branch_the_remote_already_has_is_not_read_again`, `test_a_branch_only_local_is_read_whole`).
3. **checked at the pre-push — AGREE with a limit.** The shipped `.githooks/pre-push` calls `core/hooks_check.py --pre-push --remote "$remote"` (else the harness `git config bvh.harness` names, else `harness_unset`), and `prepush_command` reads every commit the push brings as blobs (the C cases below). **The limit:** the shipped hook does **not** read the record. The record is read at a push only by the *bar's* prepush verb (`packages/arguspilot/bar/manifest.py:147`, and only when the project's prepush manifest names its hook); a plain `git push` through the shipped hook is scanned and nothing else. So a hook replaced after the launch (an `exit 0` body) pushes unscanned: the scan is the hook that runs, and no record stands between the two. The clause's "checked at ... pre-push" is shown for the *scan*, not for "the hook is still the one the launch probed".
4. **CI repeats — AGREE.** `.github/workflows/ci.yml:154` runs `scripts/ci_hooks_check.py`, which builds a scratch repository with an honest pre-push hook (a real `rev-list`/`diff-tree` gate) and then an empty one, and requires the shipped `hooks_check.py` to accept the first and refuse the second. A note: the scratch hook is that file's own regex gate, not the shipped `.githooks/pre-push`, so the repeat proves the checker, not the shipped hook's engine lookup (the engine cases are the O11 unit tests').

Traceability note: the registry's `CTL-4` entry at `18703f05` carries only "unset hooksPath refused" and a mis-filed "restriction drift pages" (an MRG-4 clause); parts 2–4 above have no registry part, and `S11f-A.md` itself records that the CI-repeat part was never entered ("the plan needs a sentence").
- part: CTL-4#1

## Reading of the hook under real pushes — C

- words: A project with the shipped `.githooks/pre-push`, `core.hooksPath .githooks` and `git config bvh.harness` pointing at the `S3-O11` worktree, one local bare remote per shape, a runtime-assembled secret (`api_key = Q7z9-…`, the engine's `provider-key-assignment` rule; no literal in any file), and the remote checked for the token afterwards. 14 shapes, 16 cases:

| # | the shape | result |
|---|---|---|
| 1 | one branch, the secret in the tip | **refused** (`scan_refused`) |
| 2 | two refs in one push, the second carrying it | **refused** |
| 3 | `--force` over a ref the remote has | **refused** |
| 4 | `--tags` on a commit carrying it | **refused** |
| 5 | a tag on a **blob** carrying it | **refused** (the tag ref did not land) |
| 6 | an **octopus** merge whose resolution carries it | **refused** |
| 7 | the secret introduced, then **renamed** before the push | **refused** (both commits read) |
| 8 | a file whose name begins with a **dash** | **refused** (the blob, not the name, is read) |
| 9 | a remote named **`a/b`**, with `a` beside it | **refused** (the exclusion `--remotes=a/b` is the right glob) |
| 10 | a **stale remote-tracking ref**: the commit landed once, the remote was reset away, then pushed again | **LANDED — a fault** (the hook's own answer: `"hits": 0, "problems": []`) |
| 11 | a **shallow clone** pushing a new commit with it | **refused** |
| 12a | a git-**lfs pointer** with a clean oid | **landed — a fair limit** (git holds the pointer; the LFS object is outside git) |
| 12b | a pointer-shaped file carrying the secret line | **refused** (the text is read) |
| 13 | a file over **10 MB** with the secret at its end | **refused** (the blob is read whole) |
| 14 | **UTF-16LE without a byte order mark** | **LANDED — a fault** (the push landed; the remote holds `a\0p\0i\0_\0k\0e\0y\0…`; the hook's answer `"rules": [], "hits": 0, "problems": []`) |

Case 10, printed: after the remote's `refs/heads/main` is deleted, the local `refs/remotes/origin/main` still names the commit; the second push is excluded by `--remotes=origin`, the scan reads nothing, the push exits 0 and the secret is back on the remote. The rule ("what a push brings is what that remote lacks") is computed from the *local* tracking refs, which are stale after a remote reset — the remote lacks the commit the push brings, and the scan skips it. **Fault**: repair by asking the *remote* for the refs it holds (`git ls-remote` on the named remote, or the transport's own ref list) rather than the local tracking copy, and by treating a local tracking ref the remote does not answer as no evidence.

Case 14, printed: the bytes in the remote are the UTF-16LE secret, and the hook's answer is a clean scan with no problem. `core/scan_engine.decode` (`S3-O11`) reads text by BOM, else UTF-8 with `errors="replace"`; a BOM-less UTF-16 text decodes to replacement characters and matches no rule, and a decode that had to substitute is reported as read. **Fault, small**: a decode with U+FFFD (or a file whose bytes are not text) should be `scan_unreadable` — "a scan that read less than it found is never clean" is the engine's own rule (`scan_tree_command`'s docstring) — rather than clean. The rest of the shapes are sound: the merges, the tag on a blob, the dash name, the remote name with a slash, the rename, the 10 MB file and the shallow clone are all read.

## Reading of the launch — D

- words: **Yes**, a project can pass the launch's hooks gate with a hook that does not refuse, if a record is written by hand. Reproduced (`forge.sh`):

```
== the honest probe:
rc=1 "code": "hook_did_not_refuse"          # hooks_check --record on an 'exit 0' hook
== a forged record:
forged at <state>/hooks-probe-<identity>.json
certify rc=0 "ok": true                     # hooks_check --certify, and the launch's own read
```

The record carries `{schema, repo, identity, hook, fingerprint, code: null, at}`; `record_problem` (`core/hooks_check.py:1174-1210`) checks the schema, the project identity and the fingerprint (the hook folder's files, `.bvh/prepush.json`, the jobs' scripts, and the engine's `hooks_check.py`/`scan_engine.py`/`scan_rules.json`), and a `code` that is null — nothing signs it. The launch trusts a standing record and makes no probe (`launch_gate.py:239-250`), so a forger who can compute the fingerprint (anyone who can read the tree) and write the state root passes with an inert hook. The other two attacks are refused: a record naming **another project** is `probe_record_stale` ("names another project", the identity is the common git dir), and an **engine swapped after the record** changes the fingerprint (the engine's three files are hashed) and re-probes. The limit is the state root: the record is a memo whose value is the governor's write protection (R22), not a proof. A signature or a launch-time re-probe would be the repair; the plan's own clause does not ask for one.

## Reading of the findings list — E

- words: **Yes**, the owner still finds the list. r18 (`5ca1a911`) writes the findings as a **comment on the commit first** when the list is over a status's 255 characters (with its key line), and the status after it says how many characters stand there; a list longer than the platform's one text ends with a line stating how much is not shown, and that fitted text is the intent's body (`approval.fit`, `packages/arguspilot/bar/approval.py:523`). A kill between the two writes leaves the comment: `test_bar_approval_hosts.py::LongList::test_a_kill_between_the_two_writes_is_settled_by_the_comment` removes the status and shows the look-up reading the comment with the row's hash and writing no second comment. On GitHub the list is the check's summary and the look-up reads the check (`hosts.py:1058`). The limit: a kill **before** the comment leaves nothing on the pull request — the list is not there, and the row doubts and is re-sent by the next `post_findings`; and "the owner sees the whole list" holds only to the platform's text limit, beyond which the list ends with the count line (r18's own trade, stated, not cut).

## Reading of the five mutations — F

- words: Each applied to the `S3-O8` worktree, run through `m83.sh` with `WT` it, and restored.

| # | the new line mutated | mutation | result |
|---|---|---|---|
| 1 | `core/remote_writes.adapter_of` (`:125`) | `return "tracker"` (the pre-r17 routing) | **red** — `test_s3f_ledger_kills` 3 of 3 (the findings and both withdrawal rows) |
| 2 | `hosts.GitHubHost._findings_found` (`hosts.py:1058`) | refuse `KEY_LOOKUP_MISSING` (the old comment search's answer) | **red** — `TheFindingsKill::test_the_findings_row_is_completed_at_the_code_host` |
| 3 | Bitbucket `_approval_found`'s `remote_id` | always `"pr:<n>@<head>"` (claim an object for the absence) | **red** — `TheWithdrawalKill::test_bitbucket_completes_the_withdrawal_s_row_from_the_state` |
| 4 | both `_approval_found`s' `body_hash` | `None` | **red** — `TheWithdrawalKill::test_github_completes_the_withdrawal_s_own_row` (the `read_back == body_hash` line; `test_bar_approval_hosts` stays green on its sent rows) |
| 5 | `approval.fit` (`:523`) | a silent cut, `text[:limit]` | **red** — `test_bar_approval_hosts::LongList::test_a_list_longer_than_the_platform_takes_ends_with_a_line`, both dialects |

None of the five stays green: the r17 nodes hold their lines. For the record, the first reading's own green mutation (`hosts._same_head → True`, redundant beside the per-head listing) is still green at this head — the guard is still belt-and-braces, and the listing is what filters on the double and the real host alike.

## Repairs this reading would make

- words: 1. **The stale remote-tracking ref** (case 10): exclude by what the *remote* holds (a `ls-remote` on the named remote, or the push's own advertised refs), not by `--remotes=<name>`; a tracking ref the remote does not answer is no evidence.
2. **A decode that had to substitute** (case 14): U+FFFD (or bytes that are not text) is `scan_unreadable`, never clean.
3. **The pre-push record** (B part 3): the shipped hook could read `record_problem` before scanning — one process, the freshness of the hook it is about to trust — so a hook replaced after the launch is refused by name instead of pushing unscanned.
4. **The record is unsigned** (D): a launch-time probe when the record was not made by this launch, or a MAC over the body, would make a forged record useless; the state root's write protection is the only guard today.
DONE

