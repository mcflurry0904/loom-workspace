param(
    [Parameter(Mandatory,Position=0)]
    [ValidateSet('doctor','up','status','down','clean-ports')] [string]$Action,
    [ValidateSet('infra','dev','core')] [string]$Mode,
    [switch]$UI, [switch]$Detached, [switch]$Web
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
    if ($Mode) { $options += $Mode.ToLowerInvariant() }
    if ($UI) { $options += '--ui' }
    if ($Web -and $Action -notin @('up','status')) { throw '-Web requires up or status' }
    if ($Detached -or ($Web -and $Action -eq 'up')) { $options += '--detached' }
    if ($Web) { $options += '--web' }
    & $python -B -X utf8 scripts/loom.py @options
    $result = $LASTEXITCODE
} finally { Pop-Location }
exit $result
