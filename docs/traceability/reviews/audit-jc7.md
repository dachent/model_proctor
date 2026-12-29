# audit-jc7 — the lock on every entry (S3-O38), the one count check (S3-O36), and an own attack

Two worktrees: `c07c35ab` (O38) and `a76a3b66` (O36), both `PYTHON*` names unset, each cut reverted, both trees left at `?? _read/` only.

## (1) S3-O38 — `probe_release` and `decide_lock`

**Cuts, all red where expected:**

| cut | literal result |
|---|---|
| `scripts/lock_release.py:432` `for entry in entries:` → `entries[:1]` (the probe inspects only the first path) | `Ran 1 test in 6.535s / FAILED (failures=1)` — `EveryEntry.test_a_file_left_writable_is_named_and_not_set`; `test_a_writable_subfolder_is_named_and_not_set` also `FAILED` |
| `:474` `decide_lock`'s `... and allowed == 0 and untried == 0)` → `... and untried == 0)` (an allowed write no longer refuses the lock) | `Ran 1 test in 6.765s / FAILED (failures=1)` — `EveryEntry.test_a_file_left_writable_is_named_and_not_set` |
| `:474` `... and files >= 1 ...` removed (an empty release no longer refuses by that term) | `Ran 27 tests in 127.523s / OK` — **the whole lock file stays green** |

The third is a finding: the `files >= 1` term is never isolated by a test. `test_an_empty_release_is_never_set` passes without it because an empty release has no file for `_owner_target`, so `owner_probe` is `not_attempted` and `decide_lock`'s `owner.get("outcome") == "refused"` already fails. The node's name claims the empty-release rule; the rule it exercises is the owner probe's absence, and the term the repair added for it has no carrier. Either drop the term (it is dead) or add a case whose owner probe is faked refused while `files == 0`.

**The two questions.**

- *A time between lock and probe, or a file added after the lock?* `set_lock` (`:490-512`) applies the ACL, probes the root, probes the owner file, then calls `probe_release(release)` **without targets** — so `probe_release` re-reads `_targets(release)` at probe time. A file added after `apply_lock` and before that call **is** probed, carries no deny ACE, reads `allowed`, and `decide_lock` refuses: safe, and the record names it. A file added *between two entries of the probe* is seen by neither; the window is the probe's own duration, and only the manifest's `extra` check catches it later.
- *Who probes again at the start of the governor?* **Nobody.** The only callers of `probe_release`/`decide_lock` are inside `set_lock`. `gov/install_release.readiness` (`:952`) reads the **record** (`lock_proof(state)`) and compares the folder with its manifest, `extra` files included (`compare_manifest`, `:912` — "a file added while the release was being locked is a way to run code nobody reviewed"). So a **new file** after the lock is caught at start by the manifest, and the lock's word is the stored proof; a **new right on an existing file** (an ACL grant, no content change) is caught by neither: the manifest hashes content, and the record is history. That is the residual hole: the owner (or anything with ACL rights) can re-grant one file after `set` and every later start still reads `locked: true`. The smallest repair: `readiness` re-probes the release (every file, as `probe_release` does) instead of trusting the record, or `lock_proof` requires the record's own digests of the ACLs it read.

## (2) S3-O36 — `_prove_script` on both doors, the generated set, the bar's marker

| cut | literal result | verdict |
|---|---|---|
| `packages/arguspilot/counts.py:606` the generated loop → `enumerate([], 1)` | `Ran 1 test in 1.571s / FAILED (failures=1)` — `OneCorpus.test_a_script_that_fails_a_generated_sequence_is_not_registered`; `GeneratedSet.test_the_record_door_runs_the_same_generated_check` also `FAILED` | AGREE — one function serves both doors by construction, and both nodes red on it |
| `packages/arguspilot/bar/bar_evaluator.py:68` `#(?:done|close|wontfix)` → `#(?:done)` | `Ran 1 test in 0.007s / OK` | PARTLY — the node never writes `#close` or `#wontfix`; the marker's *breadth* is not shown |
| the same regex → `#(?:none_of_them)` | `Ran 1 test in 0.009s / FAILED (failures=1)` — `Text.test_each_marker_has_its_own_reason` | the node does depend on `#done` being caught |

**Own attack — a count script that passes every generated file and still counts wrong.** I took the shipped reference script and folded the id's case (`row["id"]` → `row["id"].lower()`, so `A` and `a` are one id):

```
REGISTERED: {'total': 4, 'rows': 10} per_class {'integration': 1, 'unit': 3}
count_rows on A/a: {'rows': 2, 'per_class': {'unit': 2}, 'duplicate': 0, 'contrary': 0, 'unclassifiable': 0, 'total': 2}
check_record REFUSED: count_mis_total | per_class: the script says {'unit': 1}; count_rows over the same rows says {'unit': 2}; duplicate: the script says 1; count_rows over the same rows says 0; total ...
```

So **it registers** — the corpus, the derived corpus and every generated file pass, because the generated ids are not drawn to differ only in case. The docstring's "proves it implements the whole contract" is therefore too strong: it proves the script on those files, not the contract. What saves the wrong count is not the generated set but **`check_record`'s own comparison with `count_rows` on the project's rows** (O28 (b)): the fold cannot be certified through the record door, and that door is how `publish_gate._count_checked` publishes. The limit to write down: a registered script's answer is only as good as `check_record` re-running the judge; any future path that used a registered script's own totals without that comparison would publish the fold. Also worth one line in `generated_files`: add a file whose ids differ only in case (and one whose classes do), since those are exactly the shapes a fold passes.

## To repair

1. **The lock's `files >= 1` term has no carrier** — drop it or write the case (owner probe faked refused, no files). **S.**
2. **No re-probe at the governor's start** — an ACL re-granted on one file after `set` is never seen; `readiness` should probe again or `lock_proof` should hold the ACL digests. **M.**
3. **The bar's marker breadth** — add `#close` and `#wontfix` to the node's texts. **S.**
4. **`generated_files`** — add a case-differing id file (the fold passes every file today); and soften `_prove_script`'s docstring "the whole contract". **S.**

DONE
