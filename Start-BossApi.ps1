#Requires -Version 7.4
param([ValidateRange(1024, 65535)][int]$Port = 8411, [switch]$Check)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Missing local Python environment. See QUICKSTART.md.' }
$runtime = Join-Path $env:LOCALAPPDATA 'SmartRecruit-Boss-Standalone'
$tokenPath = Join-Path $runtime 'api-token.dpapi'
if (-not (Test-Path -LiteralPath $tokenPath -PathType Leaf)) {
    if ($Check) { throw 'The standalone API has not been configured.' }
    [void](New-Item -Path $runtime -ItemType Directory -Force)
    $random = [System.Security.Cryptography.RandomNumberGenerator]::GetBytes(32)
    $secret = ConvertTo-SecureString ([Convert]::ToHexString($random)) -AsPlainText -Force
    ConvertFrom-SecureString $secret | Out-File -LiteralPath $tokenPath -Encoding ascii -NoClobber
}
$secret = ConvertTo-SecureString (Get-Content -LiteralPath $tokenPath -Raw).Trim()
$token = [System.Net.NetworkCredential]::new('', $secret).Password
$url = "http://127.0.0.1:$Port/v1/health"

function Test-BossApi {
    try {
        $response = Invoke-RestMethod -Uri $url -Headers @{ Authorization = "Bearer $token" } `
            -ConnectionTimeoutSeconds 2 -OperationTimeoutSeconds 2 -MaximumRedirection 0 -NoProxy
        return $response.state -eq 'ready'
    } catch { return $false }
}

if (Test-BossApi) { "BOSS API ready: $url"; return }
if ($Check) { throw "The standalone BOSS API is not ready: $url" }
if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
    throw "Port $Port is already in use; no existing process was stopped."
}
$logTag = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
$stderr = Join-Path $runtime "boss-$logTag.err.log"
$stdout = Join-Path $runtime "boss-$logTag.out.log"
$dataRoot = if ([string]::IsNullOrWhiteSpace($env:BOSS_LOCAL_DATA_ROOT)) {
    Join-Path $runtime 'SmartRecruit-Boss'
} else {
    $env:BOSS_LOCAL_DATA_ROOT
}
$envPatch = @{ BOSS_LOCAL_DATA_ROOT = $dataRoot; BOSS_LOCAL_API_TOKEN = $token }
$process = Start-Process -FilePath $python -ArgumentList @('-E', '-B', '-X', 'utf8', '-m', 'boss_service.local_api', '--port', $Port) `
    -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -Environment $envPatch -PassThru `
    -RedirectStandardOutput $stdout -RedirectStandardError $stderr

for ($attempt = 0; $attempt -lt 40; $attempt++) {
    if ($process.HasExited) { break }
    if (Test-BossApi) { "BOSS API ready: $url"; return }
    Start-Sleep -Milliseconds 300
}
throw "The BOSS API did not become ready. See $stderr"
