$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = ".\.venv-bridge\Scripts\python.exe"
if (-not (Test-Path $python)) {
    py -3 -m venv .venv-bridge
    if ($LASTEXITCODE -ne 0) { throw "Could not create the bridge environment. Install 64-bit Python for Windows and try again." }
}

& $python -m pip install -r requirements-bridge.txt
if ($LASTEXITCODE -ne 0) { throw "Could not install the bridge dependencies." }
& $python -c "import MetaTrader5"
if ($LASTEXITCODE -ne 0) { throw "The MetaTrader5 package could not be imported." }

if (-not (Test-Path ".env.bridge")) { Copy-Item ".env.bridge.example" ".env.bridge" }
Write-Host "MT5 bridge installed. Configure .env.bridge with your API URL and bridge token." -ForegroundColor Green
Write-Host "Open and log in to an MT5 DEMO terminal before starting the agent."
Write-Host "Start with: .\run_bridge_windows.ps1"
