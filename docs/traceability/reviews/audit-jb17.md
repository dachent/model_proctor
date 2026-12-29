# J-b r26 — S3-O70 (`085b9ac6`, in `effaf76c`): the place links, never replaces

The parts in the registry's own numbering: this file's `LED-6#0` is the registry's `LED-6#1`, and the eleven parts of the O66 list are the registry's rows of the same ids plus one.


Base: the clone at `effaf76c`; read-only apart from the cuts, restored in a `finally`, `git status` empty after each. One process at a time. Driver: `judge/jb17_cuts.py`, `judge/jb17_cut2.py`; raw runs in the judge's scratch folder. No machine path is quoted.

## The five questions

**1. Cut `os.replace` back — is the node red?** Yes. `core/tests/test_owner_count.py::Custody.test_a_file_that_appears_beside_the_place_is_never_overwritten`, with the link block replaced by the old `os.replace`, is `Ran 1 … FAILED (failures=1)`, `AssertionError: CountRefused not raised` — the planted bytes are silently replaced. The companion `test_the_same_bytes_twice_are_the_same_copy_and_place_nothing` stays **green** under that cut, and that is honest: it is decided by the copy row before the place (the row exists, so it returns `reused` early); it is not a place node and should not be read as one.

**2. A damaged file at the name stays byte for byte?** Yes. `_place` links; `FileExistsError` goes to `_reused_or_refused` (`core/owner_count.py:948-958`), which reads the file, compares the sha256 and raises `CountRefused("custody_copy_exists", …)` without writing. The node plants other bytes, asserts the file is unchanged, that no copy row was kept, and that the staged copy was discarded.

**3. Kill between the link and the discard.** The placed name exists and the staged `<sid>.<pid>-<hex>.log` is still under `<custody>/.staging`. The sweep (`sweep_staging`, `core/owner_count.py:880-903`) globs only `<custody>/.staging/*.log`, skips a file younger than 600 s or held by a live close's lock, and unlinks **that name only**. The destination is outside `.staging` and is never touched; it is the same inode under another name, so unlinking one name leaves the placed bytes. The next close finds the destination present, reads it, and answers `reused` — the kill costs a retry, not the evidence.

**4. A volume without hard links.** `os.link` raises `OSError`; the catch at `core/owner_count.py:942-945` raises `CountRefused("custody_unwritable", …, "<destination>: <type>")`. So the close is refused **by name** (`custody_unwritable`, with the platform's exception type as the cause) before anything is placed; the `finally` discards the staged copy, the source log is untouched, and the next tick retries. Nothing in custody is lost — the close simply cannot complete on that volume. One wording gap: there is no link-specific code, so "this volume has no hard links" is only visible as the exception type in the detail.

**5. Rights — does the linked file keep the staging folder's ACL, and is that worse?** It keeps it: a hard link is the same inode, created under `.staging`, so its DACL is the one it got there. Not worse than before: `os.replace` is a rename on the same volume, and Windows keeps a file's DACL across a rename too — the placed file carried the staging-created ACL before this change as well. The one difference the link introduces: until the discard, the placed evidence is **also** reachable as `<custody>/.staging/<sid>.<pid>-<hex>.log`, so anyone allowed to write in `.staging` can modify those bytes after the place. The rename left no second name. The window is inside one close (it ends at the discard), and `.staging` is inside the governor's own custody root — a bounded widening, worth naming, not a regression in the ACL itself.

## The parts

**`S3-train13-parts.md` (11 parts, the O66/paths list): nothing left uncut.** Every row's node was already reddened in `audit-jb16` by the cut on its own rule — `Revisions.test_a_change_on_ticket_a_leaves_b_valid` (the per-ticket revision), `PathResolveTest` (out-of-root, global install, gov-only custody), `DirectWriteProbeTest` (the probe's write), `CustodyManifestTest` (the delete/rename diff), `CustodyVerb` (gov-only), and the receipt spool's custody node (the same gov-only cut). The file's labels are one ahead of the registry index again; the mapping above is by node, not by label.

**The part `core/owner_count.py` moves is not in that file: LED-6#0** (its test file imports `owner_count`, so `test_source_hash` includes it). Two cuts:

| part | rule file:line | mutation | literal result | verdict |
|---|---|---|---|---|
| part LED-6#0 | `core/owner_count.py:649-650` the close's comparison `"match": not (…)` → `"match": False` | the comparison no longer decides | `test_the_honest_log_captures_counts_and_passes` `Ran 1 … FAILED (failures=1)` at line 634, `AssertionError: False is not true` with the full comparison dict | **red** |
| (same file) | `core/owner_count.py:1656` the copy row's stored `role_counts` → `None` | the copy records no counts | the same node `Ran 1 … OK` | **miss, stated**: that node's counts come from the capture/comparison, not the copy row; the row's counts are read elsewhere |

The O70 place cut also reddens the same file's r39 node, so the hash move has a live node either way.

## Counts

- O70: 3 cuts (place-to-replace red; row-counts cut green and stated as a miss; comparison cut red), 5 node runs, every baseline `OK`.
- Parts: 11 of 11 in the train-13 list already red under `audit-jb16`; the one owner_count part (LED-6#0) red here.
- No repair, no registry change, no commit.

DONE
