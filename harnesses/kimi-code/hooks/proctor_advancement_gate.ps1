<#
.SYNOPSIS
    Kimi Code PreToolUse hook (matcher "Agent"): refuse a subagent spawn while a
    stop-severity escalation is unresolved, or while this fire's Job-0 output is
    UNKNOWN or stale.

.DESCRIPTION
    This is the HOST-LEVEL enforcement of the unified loop's advancement
    suppression (invariant I13). The prompt's Job 3 check is a readable reason;
    it is not enforcement - instruction is not enforcement. The disproof of the
    loop design (review/disprove-loop.md, rank 5) is the reason this file
    exists.

    Reads the Kimi hook event JSON from stdin. Contract (same as the other
    hooks on this host, e.g. qe-write-guard.ps1): exit 0 allows, exit 2 blocks
    and the stderr text becomes the block reason shown to the model.

    Decision path - deliberately thin, so the decision lives in one place:
      1. Escape hatches (KIMI_HOOKS_OFF=1, MODEL_PROCTOR_ADVANCEMENT_GATE=off).
      2. If the payload names a tool and it is not Agent, allow.
      3. Enumerate "<loop root>/*/installed.json"; keep the state dirs whose
         session_id matches the payload's session_id. No match means this
         session is not proctored by a bound loop: allow.
      3b. A store.json at the loop root (written by the import), or any
         `*.imported` file without one, replaces step 3: ask `loopctl
         advancement --state-root <root> --session <id>` once and block unless
         the answer is exactly {"allowed": true}. Every rule behind it lives in
         `loop_state.gate`; the hook judges nothing.
      4. For each matching state dir, ask
             python loopctl.py advancement --state-dir <dir>
         and read {"allowed": bool, "reason": str}. `loopctl advancement` is the
         single source of truth; advancement_allowed() in loopctl.py is what the
         loop suite tests directly.
      5. Not allowed -> exit 2 with the reason.

    FAIL-CLOSED AT THE GATE (a deliberate, documented deviation from the
    fail-open convention of the other hooks): when a loop IS bound to this
    session and the decision cannot be read, this hook BLOCKS. A fail-open
    spawn gate is exactly the "instruction, not enforcement" failure it was
    built to remove. With no bound loop state the hook is inert and allows.

    KNOWN LIMIT: an unreadable or deleted installed.json carries no session_id,
    so it cannot be matched to a session and the hook allows (binding such a file
    would block every session). Protecting the loop root is an ACL task, not
    this hook's. Owner escapes (KIMI_HOOKS_OFF, MODEL_PROCTOR_ADVANCEMENT_GATE)
    allow but print a NOTICE to stderr.

.REGISTRATION (NOT performed by this file)
    Registering a hook edits ~/.kimi-code/config.toml, which is in the G5
    protected set (see qe-write-guard.ps1). That is a decision-seat step with a
    non-Kimi review, not something this hook or a worker may do. The intended
    registration, once the seat approves it (<tool-dir> is the `tools` root
    that core/paths.py resolves):

        [[hooks]]
        event = "PreToolUse"
        matcher = "Agent"
        command = 'pwsh -NoProfile -NonInteractive -File "<tool-dir>/loop/proctor_advancement_gate.ps1"'

    The repo copy lives at harnesses/kimi-code/hooks/proctor_advancement_gate.ps1
    and is installed to <tool-dir>/loop/ by the flat install.

.ENVIRONMENT
    MODEL_PROCTOR_LOOP_ROOT        loop state root (default: the `loop_state`
                                   root that core/paths.py resolves; when
                                   paths.py cannot be resolved the gate falls
                                   back to its built-in root and still checks
                                   a bound loop -- it never allows early)
    MODEL_PROCTOR_LOOPCTL          path to loopctl.py (default: next to this
                                   hook, then <tool-dir>/loop/loopctl.py)
    MODEL_PROCTOR_PATHS            path to core/paths.py (default: beside this
                                   hook, then the repo's core/)
    MODEL_PROCTOR_PYTHON           interpreter (default "python")
    MODEL_PROCTOR_ADVANCEMENT_GATE "off" disables this hook

.NOTES
    ASCII-only source. Runs on PowerShell 5.1 and 7. Never executes the tool it
    inspects; never writes anything.
#>
#Requires -Version 5.1
[CmdletBinding()]
param()

$script:PathsPy = $null
# The base gate's loop root, kept in exactly one place. paths.py is the source
# when it resolves; when it cannot (missing module, bad MODEL_PROCTOR_PATHS, no
# interpreter), the gate falls back to this root and still walks the bound-loop
# decision path. Exiting early there would turn a gate into a silent allow.
$script:LoopRootDefault = 'C:/Dev/bootstrap-state/model-proctor/loop'

function Get-PythonExe {
    $python = $env:MODEL_PROCTOR_PYTHON
    if ([string]::IsNullOrWhiteSpace($python)) { $python = 'python' }
    return $python
}

function Get-LoopctlPath {
    # The installed layout keeps loopctl beside this hook; the repo keeps it
    # under loop/; <tool-dir>/loop/ is the last candidate.
    $loopctl = $env:MODEL_PROCTOR_LOOPCTL
    if (-not [string]::IsNullOrWhiteSpace($loopctl)) { return $loopctl }
    $beside = Join-Path $PSScriptRoot 'loopctl.py'
    if (Test-Path -LiteralPath $beside) { return $beside }
    $tools = Get-PathsValue 'tools'
    if (-not [string]::IsNullOrWhiteSpace($tools)) {
        $installed = Join-Path (Join-Path $tools 'loop') 'loopctl.py'
        if (Test-Path -LiteralPath $installed) { return $installed }
    }
    return (Join-Path (Join-Path $PSScriptRoot '..') 'loop/loopctl.py')
}

function Get-PathsScript {
    # core/paths.py is the one source of these roots (STO-1). Beside the hook
    # in the installed layout; the repo checkout keeps it under core/.
    if ($null -ne $script:PathsPy) { return $script:PathsPy }
    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:MODEL_PROCTOR_PATHS)) { $candidates += $env:MODEL_PROCTOR_PATHS }
    $candidates += (Join-Path $PSScriptRoot 'paths.py')
    $candidates += (Join-Path $PSScriptRoot '../../core/paths.py')
    $candidates += (Join-Path $PSScriptRoot '../../../core/paths.py')
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { $script:PathsPy = $candidate; return $candidate }
    }
    return $null
}

function Get-PathsValue {
    param([string]$Key)
    $pathsFile = Get-PathsScript
    if ($null -eq $pathsFile) { return $null }
    try {
        $value = & (Get-PythonExe) $pathsFile --get $Key 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $text = ($value | Out-String).Trim()
        if ([string]::IsNullOrWhiteSpace($text)) { return $null }
        return $text
    } catch { return $null }
}

function Block-Spawn {
    param([string]$Why, [string]$Hint)
    [Console]::Error.WriteLine("[proctor-advancement-gate] BLOCKED: $Why")
    if (-not [string]::IsNullOrWhiteSpace($Hint)) {
        # every refusal names its own way out: a snapshot nobody ticks is not a
        # stop to clear, and a broken spool file is not a finding either
        [Console]::Error.WriteLine($Hint)
    } elseif ($Why -match 'stops_unresolved') {
        # only a stop finding says to clear a finding
        [Console]::Error.WriteLine('A stop-severity finding is unresolved: the owner clears it with `python loopctl.py clear --state-dir <dir> --id <key> --reason "<why>"`, then retry.')
    } else {
        [Console]::Error.WriteLine('The advancement gate is blocked; the reason above names the rule. Set MODEL_PROCTOR_ADVANCEMENT_GATE=off only with an explicit owner decision.')
    }
    exit 2
}

function Read-JsonFile {
    param([string]$Path)
    try {
        if (-not (Test-Path -LiteralPath $Path)) { return $null }
        return (Get-Content -LiteralPath $Path -Raw -ErrorAction Stop | ConvertFrom-Json)
    } catch { return $null }
}

$bound = $false
try {
    $ErrorActionPreference = 'Stop'

    # Owner escapes still allow, but never silently.
    if ($env:KIMI_HOOKS_OFF -eq '1') {
        [Console]::Error.WriteLine('[proctor-advancement-gate] NOTICE: bypassed by KIMI_HOOKS_OFF')
        exit 0
    }
    if ($env:MODEL_PROCTOR_ADVANCEMENT_GATE -eq 'off') {
        [Console]::Error.WriteLine('[proctor-advancement-gate] NOTICE: bypassed by MODEL_PROCTOR_ADVANCEMENT_GATE')
        exit 0
    }

    $rawPayload = [Console]::In.ReadToEnd()
    if ([string]::IsNullOrWhiteSpace($rawPayload)) { exit 0 }
    try {
        $payload = $rawPayload | ConvertFrom-Json
    } catch {
        [Console]::Error.WriteLine('[proctor-advancement-gate] warning: unparseable hook payload; allowing (fail-open: no loop decision was consulted).')
        exit 0
    }

    # ---- the tool arm: this hook exists for subagent spawns ----------------
    $toolName = $null
    foreach ($prop in @('tool_name', 'toolName', 'tool')) { if ($null -ne $payload.$prop) { $toolName = [string]$payload.$prop; break } }
    if (-not [string]::IsNullOrWhiteSpace($toolName) -and $toolName -ne 'Agent') { exit 0 }

    $root = $env:MODEL_PROCTOR_LOOP_ROOT
    if ([string]::IsNullOrWhiteSpace($root)) { $root = Get-PathsValue 'loop_state' }
    if ([string]::IsNullOrWhiteSpace($root)) {
        $root = $script:LoopRootDefault
        [Console]::Error.WriteLine('[proctor-advancement-gate] warning: paths.py did not resolve the loop root; using the built-in default. A bound loop is still checked (fail closed).')
    }
    $root = ($root -replace '\\', '/').TrimEnd('/')
    if (-not (Test-Path -LiteralPath $root)) { exit 0 }

    $sessionId = [string]$payload.session_id
    if ([string]::IsNullOrWhiteSpace($sessionId)) { $sessionId = [string]$payload.sessionId }

    # ---- a root that was moved, or has renamed files: one gate call ---------
    # `store.json` is the mode; renamed files without it are already a refusal
    # (review A.1, B3). The hook has no judgement of its own here: the answer
    # must be exactly {"allowed": true} with exit 0, and anything else blocks.
    $marker = Join-Path $root 'store.json'
    $renamed = $false
    try {
        $renamed = $null -ne (Get-ChildItem -LiteralPath $root -Filter '*.imported' -File -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1)
    } catch { $renamed = $true }
    if ((Test-Path -LiteralPath $marker) -or $renamed) {
        $bound = $true
        if ([string]::IsNullOrWhiteSpace($sessionId)) {
            Block-Spawn ("the loop root '" + $root + "' was moved to a store, so a session must name itself before a spawn can be judged bound or not. Fail closed at the gate.")
        }
        $loopctl = Get-LoopctlPath
        $python = Get-PythonExe
        $stdout = $null
        $ok = $true
        try {
            $stdout = & $python $loopctl advancement --state-root $root --session $sessionId 2>$null
            if ($LASTEXITCODE -ne 0) { $ok = $false }
        } catch { $ok = $false }
        if (-not $ok) {
            Block-Spawn ("'" + $root + "' could not produce an advancement decision (" + $python + " " + $loopctl + "). A loop whose gate is unreadable does not get a spawn: fail closed at the gate.")
        }
        $decision = $null
        try { $decision = ($stdout | Out-String) | ConvertFrom-Json } catch { $decision = $null }
        if ($null -eq $decision -or $null -eq $decision.allowed) {
            Block-Spawn ("the advancement decision from '" + $root + "' was unreadable (expected JSON with an 'allowed' field). Fail closed at the gate.")
        }
        if ($decision.allowed -ne $true) {
            $hint = $null
            if ($null -ne $decision.hint) { $hint = [string]$decision.hint }
            Block-Spawn ("advancement is suppressed in '" + $root + "': " + [string]$decision.reason) -Hint $hint
        }
        exit 0
    }

    $candidates = @()
    foreach ($dir in (Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue)) {
        $installed = Read-JsonFile (Join-Path $dir.FullName 'installed.json')
        if ($null -eq $installed) { continue }
        if (-not [string]::IsNullOrWhiteSpace($sessionId)) {
            if ([string]$installed.session_id -ne $sessionId) { continue }
        }
        $candidates += [pscustomobject]@{ Dir = $dir.FullName; Installed = $installed }
    }
    if ($candidates.Count -eq 0) { exit 0 }   # this session has no bound loop
    $bound = $true

    # ---- resolve loopctl.py and the interpreter ---------------------------
    $loopctl = Get-LoopctlPath
    $python = Get-PythonExe

    foreach ($candidate in $candidates) {
        $stdout = $null
        $ok = $true
        try {
            $stdout = & $python $loopctl advancement --state-dir $candidate.Dir 2>$null
            if ($LASTEXITCODE -ne 0) { $ok = $false }
        } catch { $ok = $false }

        if (-not $ok) {
            Block-Spawn ("the loop bound to state dir '" + $candidate.Dir + "' could not produce an advancement decision (" + $python + " " + $loopctl + "). A bound loop whose gate is unreadable does not get a spawn: fail closed at the gate.")
        }

        $decision = $null
        try { $decision = ($stdout | Out-String) | ConvertFrom-Json } catch { $decision = $null }
        if ($null -eq $decision -or $null -eq $decision.allowed) {
            Block-Spawn ("the advancement decision from '" + $candidate.Dir + "' was unreadable (expected JSON with an 'allowed' field). Fail closed at the gate.")
        }
        if ($decision.allowed -ne $true) {
            $hint = $null
            if ($null -ne $decision.hint) { $hint = [string]$decision.hint }
            Block-Spawn ("advancement is suppressed in '" + $candidate.Dir + "': " + [string]$decision.reason) -Hint $hint
        }
    }

    exit 0
} catch {
    # shortcut: the post-bind catch is untested (almost nothing reaches it after the
    # candidate loop); covered by review, not a test. Upgrade when a seam is worth adding.
    if ($bound) { Block-Spawn 'internal error in the gate after a loop was bound; fail closed.' }
    # Before bind there is no loop decision to protect: a defect here is not one.
    [Console]::Error.WriteLine('[proctor-advancement-gate] warning: internal error; allowing (no loop decision was consulted).')
    exit 0
}
exit 0
