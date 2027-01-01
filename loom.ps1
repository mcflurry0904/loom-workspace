param(
    [Parameter(Mandatory,Position=0)]
    [ValidateSet('doctor','up','status','down','clean-ports','probe')] [string]$Action,
    [ValidateSet('infra','dev','core','arena','exam')] [string]$Mode,
    [switch]$UI, [switch]$Detached, [switch]$Web,
    [switch]$AutoRun, [switch]$Android, [string]$AndroidSlot,
    [ValidateRange(1,2147483647)] [int]$ActionsPerSlot,
    [string]$Strategy, [string]$Baseline
)
$ErrorActionPreference = 'Stop'
function Stop-LoomArgumentError([string]$Message) {
    [Console]::Error.WriteLine("参数错误  $Message")
    exit 2
}
if ($Mode -and $Action -notin @('doctor','up')) { Stop-LoomArgumentError '-Mode 只能配合 doctor 或 up 使用' }
if ($AutoRun -and $Action -ne 'up') { Stop-LoomArgumentError '-AutoRun 只能配合 up 使用' }
if ($Android -and $Action -notin @('doctor','up')) { Stop-LoomArgumentError '-Android 只能配合 doctor 或 up 使用' }
if ($AndroidSlot -and !$Android) { Stop-LoomArgumentError '-AndroidSlot 请和 -Android 一起用' }
if ($UI -and $Action -ne 'up') { Stop-LoomArgumentError '-UI 只能配合 up 使用' }
if ($Detached -and $Action -ne 'up') { Stop-LoomArgumentError '-Detached 只能配合 up 使用' }
if ($Web -and $Action -notin @('up','status')) { Stop-LoomArgumentError '-Web 只能配合 up 或 status 使用' }
if ($UI -and $Mode -eq 'core') { Stop-LoomArgumentError '真机模式没有 3D 窗口，请去掉 -UI' }
if ($Web -and $Mode -eq 'infra') { Stop-LoomArgumentError 'infra 只开 3D 和网关，请去掉 -Web' }
if ($Action -ne 'probe' -and ($Strategy -or $Baseline -or $ActionsPerSlot)) {
    Stop-LoomArgumentError '-Strategy、-Baseline 和 -ActionsPerSlot 只能配合 probe 使用'
}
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
        if ($ActionsPerSlot) { $options += @('--actions-per-slot', "$ActionsPerSlot") }
        if ($Strategy) { $options += "--strategy=$Strategy" }
        if ($Baseline) { $options += "--baseline=$Baseline" }
    }
    if ($Mode) { $options += $Mode.ToLowerInvariant() }
    if ($AutoRun) { $options += '--auto-run' }
    if ($Android) { $options += '--android' }
    if ($AndroidSlot) { $options += "--android-slot=$AndroidSlot" }
    if ($UI) { $options += '--ui' }
    if ($Detached -or ($Web -and $Action -eq 'up')) { $options += '--detached' }
    if ($Web) { $options += '--web' }
    & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts\loom.py') @options
    $result = $LASTEXITCODE
} finally { Pop-Location }
exit $result
