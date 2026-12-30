# J-b r27 — S3-O72 (`a01faecb`, base `67d5f838`), read as an outsider

The parts in the registry's own numbering: this file's `RUN-5#1` is the registry's `RUN-5#2`, and its `RUN-4#1` is `RUN-4#2`.


Own clone at `a01faecb`; read-only apart from the cuts, restored in a `finally`, `git status` empty afterwards. One process at a time. Driver: `judge/jb18_cuts.py`; raw runs in the judge's scratch folder. No machine path is quoted. Nothing pushed; nothing touched on a frozen branch.

## (1) RUN-5#1 — the install from the temp branch: **PARTLY**

**What holds.** `test_run5_install.py::IntegrationInstall` builds its own `git clone --shared --no-checkout` of the tree under test, checks out `HEAD`, makes `integration/probe` at that head there, and installs with `--governor-release integration/probe --repo-root <the clone>`. The revision resolved is this code at this head, the clone's refs are the test's own, and the tested tree's refs are not written. The record carries `revision` = the head's sha, `revision_name` = the branch, and the manifest agrees.

**What is not shown: the release's own code does not run.** The tick in the same node starts `_REPO/packages/arguspilot/gov/tick.py` with the release folder as `cwd` — the **checkout's** script, with `sys.path[0]` in the checkout, not the release's copy and not the entry point `install_release.task_definition` builds (the one the smoke uses). So the node proves the installer's config plus a tick by the checkout's code; "the governor installed from the … head ticks" is proven for the config, not for the release.

**Citation gap.** In `docs/traceability/at-registry.json`, RUN-5#1 ("the governor installed from the permitted sandbox integration head ticks") lists **no node** — the new file is not cited to the part.

**Cut at the root** (revision resolution):

| rule | mutation | literal result |
|---|---|---|
| `packages/arguspilot/gov/install_release.py:1183` `sha = resolve_revision(repo, revision)` | `sha = revision` (the name taken for the sha) | `IntegrationInstall` `Ran 1 … FAILED (failures=1)` at its first assert: exit 2, `argument_missing` — the release's configuration is not there (the release folder became the name's path) |

The revision resolution is load-bearing; the name cannot stand for the sha. Baseline: the same node `Ran 1 … OK` (a slow run, ~150 s).

**Verdict RUN-5#1: PARTLY** — the install-from-a-branch and the record are shown and the cut reddens them; the release's own tick is not run.

## (2) `revision_name` is information only — checked, not assumed

- **Writers/readers.** `install_release` writes it into the record and, when non-empty, into the manifest; `release.check_manifest` validates it as text **when present** and ignores it otherwise. Nothing else in `packages` or `core` reads the field. `authorized.json` carries `revision` only; update, rollback and doctor do not consult it; no hash pins the manifest's bytes.
- **Line breaks, long names, sha-like names.** `release._text` (`release.py:95-103`) accepts **any non-empty string**: a name with line breaks, of any length, or equal in shape to a sha passes. The manifest and the record are JSON (`json.dumps`), so a newline is escaped and no line-oriented reader breaks; a long name is accepted and only bloats the two files; a sha-looking name sits beside the real `revision` and nothing compares the two — a human could take the name for the sha, a decision cannot, because no decision reads it.
- **Old manifest without the field.** Valid: `if "revision_name" in body` — an old release reads as it did.
- **One asymmetry, harmless.** The record gets `str(revision).strip()` even when that is empty (`"revision_name": ""`), while the manifest omits the key when falsy.

## (3) RUN-4#1 — the child's own home: **PARTLY**

**What holds.** The child's view is read **from inside the child**: the fixture child reports its `KIMI_CODE_HOME`, the names under its `skills/`, and its home entries, from its own process. The node plants a decoy skill in the caller's own home, asserts the child home holds exactly the run's pins (and `skills.pins.json` beside them), and that the decoy is not in the child home.

**What the child can still see of the caller's home — named.** The launcher's `_child_environment` (`packages/arguspilot/run_lease.py:466-471`) copies the caller's **whole environment** and only sets `KIMI_CODE_HOME`. `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `XDG_CONFIG_HOME` and every other variable stay the caller's, so from inside the child:

- `~/.kimi-code/config.toml` — the caller's Kimi configuration;
- `~/.kimi-code/sessions/` — the caller's session records;
- `~/.kimi-code/skills/` — the **decoy itself**, reachable through `HOME` even though it is absent from the child's `KIMI_CODE_HOME`;
- any credential file or profile map the caller's configuration names under the home, and any credential the caller exported into the environment (the whole map is copied);
- the caller's other homes a plugin would look in (the Claude home, local app data).

The node tests the **child home's** listing, not `Path.home()`: the decoy is not in the seeded home, and it is still readable through the caller's `HOME`.

**Cuts at the root:**

| rule | mutation | literal result |
|---|---|---|
| `run_lease.py:470` `env["KIMI_CODE_HOME"] = str(child_home)` | the caller's home instead | `test_the_child_sees_only_its_own_seeded_home` `Ran 1 … FAILED (failures=1)` — the marker's home is not the run's `out/home` |
| `core/skill_pins.py:233` `return seed(home, role, source, pins)` | nothing seeded (the home is made, no record) | same node `Ran 1 … FAILED (errors=1)` — `FileNotFoundError` on the home's `skills.pins.json` |

Baselines for both: `Ran 1 … OK` (~45-50 s each).

**Verdict RUN-4#1: PARTLY** — the Kimi-home isolation is shown from inside the child and both cuts redden it; the caller's home itself is not isolated (HOME and the environment are copied), and this node does not look there. The registry's RUN-4#1 text ("the invocation observed in a real child home is deferred live") is a live observation; this node is a real child in a temporary home — more than the registry promises from a fixture, short of the live one.

## Counts

- 3 cuts, all red on their named node; every baseline `OK`.
- Verdicts: **RUN-5#1 PARTLY** (install shown, release's own tick not run; no registry node); **RUN-4#1 PARTLY** (child home shown from inside; the caller's home still reachable through HOME and the copied environment).
- No repair, no push, nothing on the frozen branches; tree clean at `a01faecb`.


## r28 — the r42 repair of RUN-5#1 (`3cab9cc9`)

Read only the repair. Driver: `judge/jb19_cuts.py`; one process at a time; no machine path here; nothing pushed.

**The node now starts the release's own entry point, with the command `task_definition` builds.** `test_run5_install.py::IntegrationInstall` takes `task = install_release.task_definition(folder, config=config)`, asserts the command is `<release>/runtime/python.exe`, that the argv names `<release>/<install_release.ENTRY>`, that the working folder is the release, and runs `task["argv"]` in `task["working_directory"]` — no task registered.

**Which code ran — proven, three ways:** the command's own argv (the release's interpreter and entry), the tick's own report (`release.inside: true`, with `ok: false` and `runtime/python.exe` in `changed` — the node says plainly it copied a real runtime after the install and took the lock off, so the release is not claimed pristine), and the damage half (the release's `ENTRY` prepended with `raise SystemExit(9)`; the same command exits non-zero and prints no report).

**My cuts.**

| cut | result |
|---|---|
| the **checkout's** `tick.py` prepended with `raise SystemExit(9)` for the whole run, the release untouched (the installer reads the clone at the sha) | `Ran 1 … OK` — the checkout's file is not the one that runs; a damaged checkout does not disturb the tick |
| the node's damage half aimed at the checkout instead of the release's `ENTRY` | `Ran 1 … FAILED (failures=1)` — `assertNotEqual(damaged.returncode, 0)`: with the damage off the release's copy the command ticks and prints a full report; the damage only bites when it hits the release's file |

Baseline: `Ran 1 … OK`. On this loaded machine each run is ~4 minutes (the report's 80 s was measured unloaded; the time is the installer's own hashing).

**Outside its temp folder: nothing.** By code every write is under the test's temp root — the governor root, the clone, the release, the release's `pycache_prefix`, the tick's state; the installer's governor branch returns before the skill install (`scripts/install.py:508`), so the caller's skills home is not touched even though no `--skills-dir` is passed; the test's `BVH_ROOT` change is restored in a cleanup. After my runs `git status` is clean and the only ignored entry is a pre-existing folder unrelated to the test.

**Verdicts.** **RUN-5#1: HOLDS** — the earlier PARTLY is repaired: the release's own command and entry point run, the identity of the code is proven by the report and by a damage that only bites the release's copy, and the one thing not pristine (the runtime and the lock) is named and asserted rather than hidden. **RUN-4#1: PARTLY, unchanged** — the child's Kimi home is isolated and read from inside, but `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA` and `XDG_CONFIG_HOME` are the caller's, so the caller's `~/.kimi-code` (config, sessions, skills) and any exported credential remain reachable; the r42 node `test_the_caller_home_still_reaches_the_child` now pins that as the named limit, which stands and is not repaired here.

DONE
