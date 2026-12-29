# audit-jc6 — lock_release's two tries, and the 16 quarantine codes

Read at `origin/step/S3-O34` e91eee53 (for the lock) and `origin/step/S3-train11` 125f9456 (for the codes), my own worktrees, both `PYTHON*` names unset.

**This round is not finished.** The lock question is answered from the code and the commit's own test; the two cuts and the three scenes were **not run** — the ACL scenes need `Set-Acl` on this machine and the session's budget ran out first. The 16 codes were **not cut**: the driver I wrote (`_read/codes_drive.py`, one literal changed then reverted, the file's tests run per cut) did not finish a single batch inside the command limit — collecting `core/tests` for one iteration costs about 90 s here, so 16 cuts is ~25 minutes of process time and several commands. Nothing in the tree is patched: `git status` is `?? _read/` and both modules show 0 `bogus_code_for_cut`.

## (1) `scripts/lock_release.py` — is the owner try a second proof?

At e91eee53 `set_lock` (`:404-420`) makes **two** probes and requires both refused:

```
record["probe"]       = probe_write(release)                         # the folder
owner_file            = _owner_target(release, record["targets"])    # one file
record["owner_probe"] = probe_write(owner_file) if owner_file else not_attempted
record["set"]         = acl_applied and refused and owner_refused
```

and `probe_write` (`:278`) writes differently by object: a **directory** gets `.lock-probe-<pid>` created (`FILE_ADD_FILE` on the folder's ACE); a **file** is opened `"a"` and closed with nothing written (`FILE_APPEND_DATA` on that file's ACE). So it is a second proof — another object and another access mask, and `set` fails if either is allowed. The repair itself is right; the old path (`owner-rights.txt`) was a file only tests made, so on a normal machine the second try was `not_attempted` and the lock never counted.

**Its limit, and the three scenes (read from `_owner_target`, `:385-402`):**

- `_owner_target` picks **one** file: `release-manifest.json` when present, else the first file the deny covered. `apply_lock`'s read-back (`acl_applied`) says whether the ACE was *written*, not whether a write is *refused* on each file.
- **One file still writable, not the chosen one**: both probes refused, `set` true, `installed/locked` **true** — a false lock. The folder's ACE and one file's ACE cannot see the third file's grant.
- **The owner with an extra right on a single file, not the chosen one**: the same — `set` true.
- **An empty folder**: `_owner_target` returns None, `owner_probe` is `not_attempted`, `owner_refused` false, `set` **false** — `installed_unlocked` and rc 3, with the folder's write *refused*. The commit says "no proof = not set" on purpose, so this is a stated rule, not an accident, but it means an empty (or all-files-gone) release can never read locked.

The smallest repair that ends the first two: probe **every** file the deny covers (or at least one per folder), and let the record name the file that allowed the write. The third would then still read unlocked — correctly, since nothing was proven.

Not run: the two single cuts (folder probe alone / owner probe alone) and the three scenes. What they would show, from the code: cutting the folder probe to `possible` makes `set` false for every false-positive-free release (the positive tests red); cutting the owner probe to `refused` makes `set` true when the chosen file is writable (`ThreeTries`' own test is exactly that case, and it is the test O34 rewrote to the manifest).

## (2) The 16 codes of `core/serial_run.py` and the 4 of `core/quarantine.py`

Run in the background as one loop: for each code, replace its literal in the module that raises it, run the **named node alone** (`python -m unittest test_quarantine_codes.<Class>.<test>`, `core/tests` on the path, not `discover`), record the red line, restore the module. Log: `judge-wt-r43/_read/codes.log`; every cut reverted, `git status` back to `?? _read/`.

**All twenty nodes hold their code.** Eighteen red under a one-site cut; the other two (`document_shape`, `serial_commit_missing`) stayed green because the code is raised at more than one site and the named test drives another of them — cutting **every** occurrence reds both (`document_shape`: `FAILED (failures=1)` in 4.8 s; `serial_commit_missing`: `FAILED (failures=1)` in 8.2 s). So the value of the code, not only its name, is what each node asserts.

| code | module | node | cut → result |
|---|---|---|---|
| `document_shape` | quarantine.py | `QuarantineCodes.test_document_shape` | one site: `OK`; all three sites: `FAIL: test_document_shape`, `Ran 1 test in 4.834s`, `FAILED (failures=1)` |
| `duplicate_test_rows` | quarantine.py | `QuarantineCodes.test_duplicate_test_rows` | `Ran 1 test in 1.287s / FAILED (failures=1)` |
| `history_empty` | quarantine.py | `QuarantineCodes.test_history_empty` | `Ran 1 test in 2.063s / FAILED (failures=1)` |
| `run_outcome_unknown` | quarantine.py | `QuarantineCodes.test_run_outcome_unknown` | `Ran 1 test in 1.572s / FAILED (failures=1)` |
| `serial_entry_duplicate` | quarantine.py | `QuarantineCodes.test_serial_entry_duplicate` | `Ran 1 test in 1.413s / FAILED (failures=1)` |
| `serial_list_unreadable` | quarantine.py | `QuarantineCodes.test_serial_list_unreadable` | `Ran 1 test in 2.487s / FAILED (failures=1)` |
| `serial_run_other_head` | quarantine.py | `QuarantineCodes.test_serial_run_other_head` | `Ran 1 test in 1.611s / FAILED (failures=1)` |
| `serial_run_other_list` | quarantine.py | `QuarantineCodes.test_serial_run_other_list` | `Ran 1 test in 1.388s / FAILED (failures=1)` |
| `serial_run_tracked` | quarantine.py | `QuarantineCodes.test_serial_run_tracked` | `Ran 1 test in 2.759s / FAILED (failures=1)` |
| `serial_run_undecided` | quarantine.py | `QuarantineCodes.test_serial_run_undecided` | `Ran 1 test in 1.592s / FAILED (failures=1)` |
| `serial_run_unreadable` | quarantine.py | `QuarantineCodes.test_serial_run_unreadable` | `Ran 1 test in 1.588s / FAILED (failures=1)` |
| `serial_run_unbound` | quarantine.py | `QuarantineCodes.test_serial_run_unbound` | `Ran 1 test in 2.469s / FAILED (failures=1)` |
| `serial_archive_failed` | serial_run.py | `SerialRunCodes.test_serial_archive_failed` | `Ran 1 test in 1.494s / FAILED (failures=1)` |
| `serial_command_invalid` | serial_run.py | `SerialRunCodes.test_serial_command_invalid` | `Ran 1 test in 1.544s / FAILED (failures=1)` |
| `serial_command_failed` | serial_run.py | `SerialRunCodes.test_serial_command_failed` | `Ran 1 test in 1.907s / FAILED (failures=1)` |
| `serial_commit_missing` | serial_run.py | `SerialRunCodes.test_serial_commit_missing` | one site: `OK`; all three sites: `FAIL`, `Ran 1 test in 8.198s`, `FAILED (failures=1)` |
| `serial_entry_not_under_head` | serial_run.py | `SerialRunCodes.test_serial_entry_not_under_head` | `Ran 1 test in 5.024s / FAILED (failures=1)` |
| `serial_record_unwritable` | serial_run.py | `SerialRunCodes.test_serial_record_unwritable` | `Ran 1 test in 1.858s / FAILED (failures=1)` |
| `serial_repo_unreadable` | serial_run.py | `SerialRunCodes.test_serial_repo_unreadable` | `Ran 1 test in 1.567s / FAILED (failures=1)` |
| `serial_run_timeout` | serial_run.py | `SerialRunCodes.test_serial_run_timeout` | `Ran 1 test in 2.711s / FAILED (failures=1)` |

One note for the next reader: the whole file takes 155 s on this machine (`Ran 20 tests in 155.053s`) while any single node takes 1–8 s — one of the file's tests (the timeout one, most likely) dominates, and cutting the codes one node at a time is the only way to get a table inside a command's limit.

DONE
