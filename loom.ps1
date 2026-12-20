param(
    [Parameter(Mandatory,Position=0)]
    [ValidateSet('doctor','up','status','down','clean-ports','probe')] [string]$Action,
    [ValidateSet('infra','dev','core','arena')] [string]$Mode,
    [switch]$UI, [switch]$Detached, [switch]$Web,
    [ValidateRange(1,2147483647)] [int]$ActionsPerSlot,
    [string]$Strategy, [string]$Baseline
)
$ErrorActionPreference = 'Stop'
$python = "$HOME/miniconda3/python.exe"
if (!(Test-Path $python)) { throw "Missing $python (requires PyYAML and psutil)" }
Push-Location $PSScriptRoot
try {
    try {
        $utf8 = [System.Text.UTF8Encoding]::new($false)
        [Console]::OutputEncoding = $utf8
        $OutputEncoding = $utf8
    } catch {}
    if (!(Test-Path .env)) { Copy-Item .env.example .env }
    $options = @($Action.ToLowerInvariant())
    if ($Action -eq 'probe') {
        if ($Mode -or $UI -or $Detached -or $Web) { throw 'probe uses the running arena stack' }
        if ($ActionsPerSlot) { $options += @('--actions-per-slot', "$ActionsPerSlot") }
        if ($Strategy) { $options += "--strategy=$Strategy" }
        if ($Baseline) { $options += "--baseline=$Baseline" }
    } elseif ($Strategy -or $Baseline -or $ActionsPerSlot) {
        throw '-Strategy, -Baseline and -ActionsPerSlot require probe'
    }
    if ($Mode) { $options += $Mode.ToLowerInvariant() }
    if ($UI) { $options += '--ui' }
    if ($Web -and $Action -notin @('up','status')) { throw '-Web requires up or status' }
    if ($Detached -or ($Web -and $Action -eq 'up')) { $options += '--detached' }
    if ($Web) { $options += '--web' }
    & $python -B -X utf8 scripts/loom.py @options
    $result = $LASTEXITCODE
} finally { Pop-Location }
exit $result
