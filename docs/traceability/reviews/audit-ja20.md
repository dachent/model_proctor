The parts in the registry's own numbering: the audit's `CTL-8` part 3 (0-based #2) is the registry's `CTL-8#3`.

# audit-ja20 — CTL-8 part 3 (S4-O2) at c1541669, read as an outsider

Base: `step/S4-O2` = `c1541669d10263d92f0da4e5e722746e1fb8e9b2`, whose base `integration/s4` = `94a98389` is an ancestor of it. Detached in my own clone; clean before and after every run; no commit, no push. I did not write the node.

Node: `packages/arguspilot/tests/test_s4_onboarding_agent_files.py::OnboardingLeavesTheTargetAlone.test_a_targets_own_agent_files_are_byte_equal_after_onboarding`. It builds a fixture target repository with its own `AGENTS.md`, `CLAUDE.md`, `.agents/rules/one.md` and a source file, commits it, onboards it through the shipped `packages/arguspilot/ops.py init` (cwd = the target, config-only, no `PYTHON*` name set), then compares the target's whole snapshot (sha256 per relative path, `.git` aside) plus `git status --porcelain --untracked-files=all`, and requires the onboarding's own record (`init.json`) and store to exist.

## The plants — one at a time in `ops.py init`

Each plant was one line inserted into `init` (the shipped path the node runs), just before the state root is made; the node was run alone; the line removed and the file restored with `git checkout --` after each.

| plant | red line (literal, paths trimmed) | what it shows |
|---|---|---|
| a changed `AGENTS.md` of the target | `FAIL: test_a_targets_own_agent_files_are_byte_equal_after_onboarding … AssertionError` at `assertEqual(snapshot(target), before, "the onboarding changed a file of its target")` — the snapshots differ at `AGENTS.md` | the node sees a changed agent file |
| a changed file in the rule folder | the same assertion, the snapshots differ at `.agents/rules/one.md` | the rule folder is inside the snapshot, not skin-deep |
| a new file in the target | the same assertion, the snapshots differ at `onboarded.txt` (present after, absent before); it would also fail the empty `git status` line | a new file is caught as a difference, not only a changed one |
| a deletion of `CLAUDE.md` | the same assertion, the snapshots differ at `CLAUDE.md` (absent after) | a deletion is caught |
| `init` returns early without its record (`return {"initialized": True}` after the config is validated) | `ERROR: test_a_targets_own_agent_files_are_byte_equal_after_onboarding … FileNotFoundError … 'init.json'` | an onboarding that does nothing cannot pass: the node requires the record and the store |

The write (and the unlink) went through **unrefused** in each plant — nothing in `ops.py init` guards a target path; the node reds on the target's bytes, which is its subject. After the last restore the node is green with `HOME` and `USERPROFILE` on an empty folder: **Ran 1 in 17.193 s, rc 0**, and `git status` in the tree is empty.

## The plan's clause, and the author's PARTLY

The plan row itself cannot be quoted here: `design/HARNESS_V3_PLAN.md` is not in this clone — there is no `design/` folder, the path has no history in this repository, and the reachable checkouts beside it do not carry it. The in-tree statements of the clause are the registry part ("onboarding leaves the target agent files unchanged (S-E2Ea)") and `docs/steps/S1a.md`'s row B ("Global and target agent files outside the allowlist").

On those words the clause is a **behaviour — the files are unchanged — and this node shows it**: the four plants each red the byte comparison, and the no-record cut reds the "it did something" half. The author's PARTLY is about something the sentence does not claim: the onboarding never *resolves* a target path, so no guard is asked on it. That guard is a separate rule: in this tree it is STO-1's "one write-path source" (`core/paths.resolve`, which refuses an agent-rule write outside a repository's own root and has its own nodes). CTL-8's in-tree text is the single-file/allowlist rule, not a write guard. So the missing guard is **not** a missing half of CTL-8 — it is STO-1's rule, present and proven elsewhere and simply never called by this path.

## The documented path

`docs/ONBOARDING.md` tells the operator of a project that is not this repository to run a second command: `python scripts/install.py --hooks <repo-root>`. It writes `<repo-root>/.githooks/pre-push` and sets `core.hooksPath` and `bvh.harness` in the target, refusing to overwrite a hook the target already has. That is a documented command that writes into the target, and the node covers only `ops.py init`. It writes no agent file — `AGENTS.md`, `CLAUDE.md` and the rule folder are untouched by it — so the CTL-8 clause is not broken by the command; but the node does not exercise the document's second onboarding command, and a future change that made that command write an agent file would be seen by no node.

## Verdict

**PROVEN** for the clause as it is worded in this tree (a behaviour: the target's own agent files are unchanged after onboarding; four plants red the byte comparison, the no-record cut reds the "did something" half, and the node is green after restore with an empty home). The author's PARTLY stays as a note, not a gap: the missing write guard belongs to STO-1's rule and is not asked on this path. The one uncovered documented path is `scripts/install.py --hooks`, which writes a non-agent file into the target.

Skill folders (`~/.kimi-code/skills`, `~/.claude/skills`, `~/.codex/skills`) listed before and after: identical (271 lines), and all three folders' own times predate today's runs.


c1541669d10263d92f0da4e5e722746e1fb8e9b2

DONE
