param([switch]$OpenDashboard)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$baseUrl = "http://127.0.0.1:8000"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$serverArgs = @("-B", "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000")
$env:MYFX_LOCAL_RECOVERY = "0"

function Test-DashboardReady {
    try {
        $build = Invoke-RestMethod "$baseUrl/recovery-build-4" -TimeoutSec 1
        return $build.build -eq "MYFX-RECOVERY-4" -and $build.enabled -eq $false
    } catch {
        return $false
    }
}

if ($OpenDashboard -and (Test-DashboardReady)) {
    Start-Process "$baseUrl/dashboard.html"
    exit 0
}

if (-not (Test-Path ".env")) { throw "Missing backend\.env. Run .\setup_api_windows.ps1 and configure secrets first." }
if (-not (Test-Path $python)) { throw "Missing the API Python environment. Run .\setup_api_windows.ps1 first." }

if (-not $OpenDashboard) {
    & $python @serverArgs
    exit $LASTEXITCODE
}

$server = Start-Process -FilePath $python -ArgumentList $serverArgs -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
$deadline = [DateTime]::UtcNow.AddSeconds(15)
while ([DateTime]::UtcNow -lt $deadline) {
    if (Test-DashboardReady) {
        Start-Process "$baseUrl/dashboard.html"
        exit 0
    }
    if ($server.HasExited) { break }
    Start-Sleep -Milliseconds 300
}
throw "The dashboard could not start on port 8000. Run backend\run_api_windows.ps1 in PowerShell to see the startup error."
