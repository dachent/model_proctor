# S-IMP: Port from argus-pilot

## What you get
- The selected `argus-pilot` modules are in the harness repo: tracker, receipt-check and dispatch-check, each with its tests.
- Council and disproof modules are cut and the source-project files are dropped; an import scan on the merged tree finds no reachable council import.
- The root `AGENTS.md` is the one agent-instruction file, and it carries no status that joins merge and done.
- `gitleaks dir` reports 0 hits and the repo stays at or under 20 MB.
- Each ported module records its `argus-pilot` source SHA, and its tests pass through the target entry point.

## Work packages
The split into lanes, and the paths of new files, are fixed in the step plan before code starts.
The plan gives this step one wave of 3 lanes and names this work:
- Cut the council/disproof modules and drop the source-project files (COU-4).
- Port the tracker modules with their tests (TRK-2).
- Port the receipt-check module with its tests (LED-3).
- Port the dispatch-check module with its tests (MRG-1).
- Merge the `argus-pilot` rules into the root `AGENTS.md` (CTL-8).
- Scan and stage: `gitleaks dir`, and the port is scanned in a local clone (`gitleaks dir`, the scope gate and a reviewer read) before its first push (STO-4).

## Not in this step
- The bar evaluator that uses the ported dispatch checks: S5.
- The live tracker adapter work: S6.
- The ledger as `control.db`: S2.
- The council runner: S8; council modules are cut here and never imported.

## Files it may change
- `AGENTS.md` (existing, repo root): rules merged.
- New ported module files and their tests (the plan gives no paths).

## Done when
- `CLO-1` (trace row 2, shared with S6): the root `AGENTS.md` carries no merged-and-done status.
- `MRG-1` (trace row 7): the ported dispatch checks serve the bar; the refusal suite that exercises them runs in S5.
- Step-row checks with no AT id: scope gate and baseline green on the merged tree; no reachable council import; repo <= 20 MB; source SHAs recorded; scan 0 hits.
- Gate: GB.

## Depends on / unblocks
- Depends on S0 and on OA-11, your `argus-pilot` PR stack, which may land up to 7.45 h after G0.
- Unblocks S6, S5 and S-PLN.

## Risks and your part
- The repo is public: a scope-gate miss is published on push, so the scan in a local clone comes before the first push (D-9).
- OA-11 is yours: if the stack is not landed or closed by 7.45 h after G0, S6 and S-PLN start late.
- Ported modules must pass the scope gate, and the plan does not name their target paths.
