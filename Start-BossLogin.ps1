param([string]$Account, [switch]$Standalone)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Missing local Python environment. See QUICKSTART.md.' }
if (-not $Account) { $Account = Read-Host 'Enter the existing BOSS account alias' }
if ($Account -cnotmatch '^[a-z0-9][a-z0-9_-]{0,63}$') { throw 'Invalid BOSS account alias.' }

$previousDataRoot = $env:BOSS_LOCAL_DATA_ROOT
Push-Location -LiteralPath $PSScriptRoot
try {
    # Login, workbench and the standalone API must always open the same profile.
    # -Standalone is kept for compatibility and forces the canonical standalone root.
    if ($Standalone -or [string]::IsNullOrWhiteSpace($env:BOSS_LOCAL_DATA_ROOT)) {
        $runtime = Join-Path $env:LOCALAPPDATA 'SmartRecruit-Boss-Standalone'
        [void](New-Item -ItemType Directory -Force -Path $runtime)
        $env:BOSS_LOCAL_DATA_ROOT = Join-Path $runtime 'SmartRecruit-Boss'
    }
    & $python -E -B -X utf8 -m boss_service.browser login --account $Account
    if ($LASTEXITCODE -ne 0) { throw "BOSS login exited ($LASTEXITCODE)." }
} finally {
    $env:BOSS_LOCAL_DATA_ROOT = $previousDataRoot
    Pop-Location
}
