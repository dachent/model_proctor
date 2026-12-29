Read-only, `origin/step/S3-O11` at `523010e9` against `640d6571` (r38, r39). Every
line is a run; the scripts are in `judge/attack-o11c/` plus the ones written here
(`_attack/` in the removed worktree, copied out). Synthetic values assembled at
run time, never printed. Two spellings are redacted for this public copy: the
drive-letter illustration in finding (b) reads `<drive>:/repo/docs/fixture.txt`,
and the SSH2 header is spliced (`---- BEGIN SSH2 PRIVATE ` + `KEY ----`) the way
the engine's own tests splice it, so the review carries no shape its rule names.

# My second-s3l findings, tried again

| my finding | own input at this head | verdict |
|---|---|---|
| **BLOCKING: 22c, a hook that delegates to a helper** | `record made: None`; `launch before the swap: ok=True`; gut the helper; `after the helper was gutted: record stands? True`; `launch after the swap: ok=True`; **`push with a secret: rc=0 landed=True`** | **STILL OPEN** — `harness_hook()` resolves beside the *running* module, and a project that vendors `core/hooks_check.py` (the shipped shape) compares its own hook with itself; the helper is outside both the hooks folder and the engine. `spec: harness_hook()` (READ ONLY for the non-vendored twin: there the module is the harness's, so the comparison is real) |
| **BLOCKING: 22e / (a), a plain folder** | `_hooks(<plain folder>)` → `launch_gate.LaunchRefused: hooks_refused: … repo_not_a_repository`; the CLI started in a plain folder → **exit 4**, `"code": "hooks_refused"`, `repo_not_a_repository` | **CLOSED** (neighbours: `--repo` at a plain folder is the same call; a folder that is a repository with no commit has its own code) |
| **BLOCKING: 21a, the test and the first push** | their node, rule off (`if pushed: source = pushed[0]` before `over`): **FAILED** — `test_21a_a_push_cannot_allow_its_own_secret` (`0 == 0 : a push allowed its own secret`) and the new `test_21a_an_empty_remote_reads_no_list_and_names_the_way_out`; my own first push carrying its own list: `own-list-empty push: (1, … no reviewed list was read … pre-push: … refused)` | **CLOSED** (see question 1 for its neighbours — the side-branch shape is open) |
| SHOULD: 19, commit and tag headers | an `AKIA…`-shaped author name, message clean: `author push: (1, … scan refused)` | **CLOSED** — the whole body (headers and message) is read now; neighbours: a tag's tagger header and a commit's `encoding` header go through the same `partition`-free read |
| SHOULD: 20c, the SSH2 key block | `---- BEGIN SSH2 PRIVATE ` + `KEY ---- → ['ssh2-private-key']` | **CLOSED**; neighbours: `SSH2 ENCRYPTED → ['ssh2-private-key']`; a three-dash spelling `→ []` (not a platform's shape, a fair miss) |
| SHOULD: 18, a space before the quote | `{"api_key " : "<key>"} → ['provider-key-assignment']` | **CLOSED**; neighbours: a space *inside* the name `→ []` (pre-existing, NIT); two spaces before the colon `→ hit` |
| SHOULD: (b), `lstrip("./")` | entry `docs/fixture.txt`: `.docs/fixture.txt`, `docs/../docs/fixture.txt`, `/docs/fixture.txt`, `<drive>:/repo/docs/fixture.txt` **all `['provider-key-assignment']`** (no longer covered); `./docs/fixture.txt` covered (one path); an entry with `..` covers nothing (`reviewed_path → None`) | **CLOSED** |
| SHOULD: (c), the letters-only value | `api_key = <32 letters> → ['provider-key-assignment']`; `Bearer <36 letters> → ['bearer-token']` | **CLOSED for the plain shape** — see question 2 for the definition arm |
| NIT: 23, the probe's `sync:` prefix | not re-run; the probe messages are still `sync: <random>` | unchanged, NIT |

# The lead's four questions

| # | run | severity |
|---|---|---|
| **1. A list planted on a side branch, then used for a new ref** | `side push: (0, …, "hits": 0)` (the list alone lands on `refs/heads/side`, its commit ground to sort first: `the side tip sorts before main's: True`); then `new-branch push: (0, …, "asked": 2, "excluded": 2, "objects": 3, "blobs": 1, "hits": 0)` — **the secret landed under the planted list**. The tag variant the same: `a tag on it: (0, …)`, then `new-branch push: (0, …, "hits": 0)`. **How bad:** two pushes, no review, any path/rule the list names (the digest is over the matched text the pusher chooses). The fallback takes `sorted(have)[0]` — "one of the remote's commits, the smallest sha" — and a sha is grindable (`commit --amend` until it sorts first, a few tries). **Smallest rule that ends it:** the fallback may read only the **default branch's** commit (`ls-remote` keeps the names: `refs/heads/<HEAD's target>`), never any sha the remote holds. Until then: a new ref on a remote with commits reads a list nobody reviewed. | **BLOCKING** |
| **2. A definition elsewhere frees a letters-only value** | `api_key = <32 letters> → ['provider-key-assignment']`; with `<the value> = 1` on another line `→ [] (no hit)`; as a def parameter `→ [] (no hit)`; in a comment only `→ hit`; quoted with the definition line `→ hit`; `Bearer` ignores the arm entirely (`→ hit`). **Without intent:** yes — a file that carries `token = 1` (a table, a doc line, a Python constant) frees any *other* line's letters-only value of the same spelling, and a pushed file controls both lines. The rule frees a value when it is "defined" anywhere in the same text; an attacker writes the definition line beside the value. **Smallest rule:** accept a definition only in the same *file's* code lines the value is used from (not any line anywhere), or drop the arm and keep the underscore test; the definition arm was bought to keep 21b's named-constant case green. | **SHOULD** |
| **3. Does the harness tell an agent to skip the hook?** | the refusal itself: `"a first push needs the base on the remote first (a hooks-off push by the owner), because a push never allows its own secret."` (`core/hooks_check.py:1269`); the probe's own code uses `--no-verify` and `core.hooksPath=/nonexistent` (`:673, :683`); the merge train runs `commit --no-verify` (`core/merge_train.py:1206`); their own test seeds with `git push --no-verify` (`test_r37_hardening.py:148`). The docs (`AGENTS.md`, `docs/ONBOARDING.md`, `docs/steps/*`) name no bypass; my own earlier report does (`docs/traceability/reviews/second-s3h.md:201`). **Yes**: the product's refusal text names a hooks-off push as the way out, qualified "by the owner", in a message any agent reads; the qualification is the only guard. | **SHOULD** |
| **4a. A merge of a branch the remote has** | the side branch pushed **hooks off** (carrying a 32-char `api_key` value), then merged into main: `merge push: (0, …, "objects": 1, "blobs": 0, "hits": 0)` — **lands**; the objects are the remote's own, so the walk excludes them. Fair for "what this push brings"; the secret reaches the default branch through a hooks-off side push, which is exactly question 3's sentence. | SHOULD (with 3) |
| **4b. A force push** | `force back to the first: (0, …, "objects": 0, "blobs": 0, "hits": 0)` — lands, nothing new. Fair. | NIT |
| **4c. A deleted ref beside a real one** | `delete+update push:` rc 0 — `main -> main`, `[deleted] side`; the list comes from `main`'s base (`over` holds only updated refs; a zero local sha adds nothing). Fair; a two-ref push takes the *first line's* base — the pusher controls that order, but both bases are the remote's own reviewed artifacts (a limit, not a hole). | NIT |

# The parts, one mutation each

| part | the plan's words | my mutation at the root | the named test, literally |
|---|---|---|---|
| CTL-4#1 | unset hooksPath refused | `read_config`: a missing `core.hooksPath` answers the default dir, no code (`return None, None, _default_hooks_dir(repo), None`) | `test_an_unset_hooks_path_is_refused` (test_hooks_check) **Ran 1 / FAILED (failures=1)** |
| MRG-4#1 | unset hooksPath refused | the same mutation | `test_an_unset_hooks_path_refuses_the_launch` (test_launch_gate) **Ran 1 / FAILED (failures=1)** |
| RUN-1#3 | lock mismatch refuses launch | `require_launch`: `if False and mismatches:` | `test_a_missing_component_is_named_and_the_exit_is_documented` (test_launch_gate::Refusal) **Ran 1 / FAILED (failures=1)** |

All three are witnessed at their own root; CTL-4#1 and MRG-4#1 are one rule with
two nodes (the module and the launch), each red on its own.

# What I attacked and found sound

- The first push now reads no list and says so (`no reviewed list was read …`),
  and my own fixture-with-its-list first push is refused.
- The headers: an `AKIA…` author name is refused at a real push.
- `reviewed_path`: `.`, `..`, absolute and drive spellings cover nothing.
- The SSH2 and PGP key blocks; the space-before-the-quote JSON key.
- A merge of a remote branch, a force-back and a delete-plus-update push: none
  publishes an object the remote did not already hold; the walk's exclusions are
  the rule, and they are named.
- The launch's plain folder: `hooks_refused`, exit 4, and `ok: True` can no longer
  be reported with `hooks.ok` not true.

DONE
